"""Hybrid RAG pipeline: .docx/.pdf/.md/.txt extraction, section chunking, SQLite vectors & RRF search."""

from __future__ import annotations

import io
import json
import math
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from docx import Document
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader

from app.config import Settings, get_settings
from app.database import utc_now

STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for",
        "from", "how", "i", "in", "is", "it", "may", "of", "on", "or", "our", "should",
        "that", "the", "their", "them", "this", "to", "us", "we", "what", "when", "where",
        "which", "who", "with", "you", "your",
    }
)

TOKEN_RE = re.compile(r"[a-z0-9]{2,}")


def _stem(tok: str) -> str:
    """Lightweight plural/suffix normalization for recruiting domain terms."""
    if len(tok) <= 3:
        return tok
    if tok.endswith("ies") and len(tok) > 4:
        return tok[:-3] + "y"
    if tok.endswith("ing") and len(tok) > 5:
        return tok[:-3]
    if tok.endswith("es") and len(tok) > 4 and tok[-3] in "sxz":
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith("ss") and len(tok) > 3:
        return tok[:-1]
    return tok


def tokenize(text: str) -> list[str]:
    """Lowercase alphanumeric tokenization with light stemming and stopword removal."""
    return [_stem(t) for t in TOKEN_RE.findall(text.lower()) if t not in STOPWORDS]


def _char_trigrams(tokens: list[str]) -> list[str]:
    grams: list[str] = []
    for tok in tokens:
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                grams.append(f"~{tok[i:i+3]}")
    return grams


def extract_text_from_file(filename: str, raw_bytes: bytes) -> tuple[str, str]:
    """Extract structured plain/markdown text from .docx, .pdf, .md, or .txt."""
    ext = Path(filename).suffix.lower()
    if ext == ".docx":
        doc = Document(io.BytesIO(raw_bytes))
        lines: list[str] = []
        # Walk body elements in document order so tables stay inside their parent section.
        for child in doc.element.body.iterchildren():
            if isinstance(child, CT_P):
                para = Paragraph(child, doc)
                text = para.text.strip()
                if not text:
                    continue
                style_name = (para.style.name or "").lower() if para.style else ""
                if "heading 1" in style_name or style_name == "title":
                    lines.append(f"# {text}")
                elif "heading 2" in style_name:
                    lines.append(f"## {text}")
                elif "heading" in style_name:
                    lines.append(f"### {text}")
                else:
                    lines.append(text)
            elif isinstance(child, CT_Tbl):
                table = Table(child, doc)
                for row in table.rows:
                    cells = [re.sub(r"\s+", " ", c.text.strip()) for c in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
        return "\n\n".join(lines), "docx"

    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(raw_bytes))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        return "\n\n".join(p for p in pages if p), "pdf"

    content_type = "markdown" if ext == ".md" else "text"
    return raw_bytes.decode("utf-8-sig", errors="replace"), content_type


def chunk_document(text: str, max_chars: int = 500, overlap_chars: int = 80) -> list[dict[str, Any]]:
    """Split text into section-aware overlapping chunks with §N section references."""
    sections: list[tuple[str, str]] = []
    current_heading = "General Policy"
    current_buf: list[str] = []

    for line in text.splitlines():
        stripped = line.strip()
        heading_match = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        numbered_match = re.match(r"^(\d+\.\s+[A-Z][^\n]{2,80})$", stripped)
        if heading_match:
            if current_buf:
                sections.append((current_heading, "\n".join(current_buf).strip()))
                current_buf = []
            current_heading = heading_match.group(2).strip()
        elif numbered_match and len(stripped) < 90:
            if current_buf:
                sections.append((current_heading, "\n".join(current_buf).strip()))
                current_buf = []
            current_heading = numbered_match.group(1).strip()
        elif stripped:
            current_buf.append(stripped)
        elif current_buf and current_buf[-1] != "":
            current_buf.append("")

    if current_buf:
        sections.append((current_heading, "\n".join(current_buf).strip()))

    chunks: list[dict[str, Any]] = []
    chunk_idx = 0
    for sec_num, (heading, body) in enumerate(sections, start=1):
        if not body:
            continue
        section_ref = f"§{sec_num}"
        if len(body) <= max_chars:
            chunks.append(
                {
                    "chunk_index": chunk_idx,
                    "section_ref": section_ref,
                    "heading": heading,
                    "content": body,
                    "token_count": len(tokenize(f"{heading} {body}")),
                }
            )
            chunk_idx += 1
            continue

        start = 0
        while start < len(body):
            end = min(len(body), start + max_chars)
            if end < len(body):
                split_at = body.rfind(" ", start + max_chars // 2, end)
                if split_at > start:
                    end = split_at
            piece = body[start:end].strip()
            if piece:
                chunks.append(
                    {
                        "chunk_index": chunk_idx,
                        "section_ref": section_ref,
                        "heading": heading,
                        "content": piece,
                        "token_count": len(tokenize(f"{heading} {piece}")),
                    }
                )
                chunk_idx += 1
            if end >= len(body):
                break
            start = max(start + 1, end - overlap_chars)

    return chunks


def _embed_external(texts: list[str], settings: Settings) -> list[list[float]] | None:
    """Request dense embeddings from configured OpenAI, Gemini, or Ollama provider."""
    provider = settings.llm_provider.lower()
    if provider == "none":
        return None

    try:
        with httpx.Client(timeout=15.0) as client:
            if provider == "openai" and settings.llm_api_key:
                base = (settings.llm_base_url or "https://api.openai.com/v1").rstrip("/")
                model = settings.embedding_model or "text-embedding-3-small"
                resp = client.post(
                    f"{base}/embeddings",
                    headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                    json={"model": model, "input": texts},
                )
                resp.raise_for_status()
                data = resp.json()["data"]
                return [item["embedding"] for item in sorted(data, key=lambda x: x["index"])]

            if provider == "gemini" and settings.llm_api_key:
                model = settings.embedding_model or "gemini-embedding-001"
                vectors: list[list[float]] = []
                for text in texts:
                    resp = client.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:embedContent",
                        params={"key": settings.llm_api_key},
                        json={"content": {"parts": [{"text": text}]}},
                    )
                    if resp.status_code == 404 and model != "gemini-embedding-001":
                        resp = client.post(
                            "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:embedContent",
                            params={"key": settings.llm_api_key},
                            json={"content": {"parts": [{"text": text}]}},
                        )
                    resp.raise_for_status()
                    vectors.append(resp.json()["embedding"]["values"])
                return vectors

            if provider == "ollama":
                base = (settings.llm_base_url or "http://localhost:11434").rstrip("/")
                model = settings.embedding_model or "nomic-embed-text"
                vectors = []
                for text in texts:
                    resp = client.post(
                        f"{base}/api/embeddings",
                        json={"model": model, "prompt": text},
                    )
                    resp.raise_for_status()
                    vectors.append(resp.json()["embedding"])
                return vectors
    except Exception:
        return None
    return None


def ingest_policy_document(
    conn: sqlite3.Connection,
    filename: str,
    raw_bytes: bytes,
) -> dict[str, Any]:
    """Extract, chunk, embed (when API key is set), and store a policy document in SQLite."""
    text, content_type = extract_text_from_file(filename, raw_bytes)
    chunks = chunk_document(text)
    if not chunks:
        raise ValueError("Uploaded document contained no readable text.")

    settings = get_settings()
    chunk_texts = [f"{c['heading']}\n{c['content']}" for c in chunks]
    dense_vectors = _embed_external(chunk_texts, settings)
    backend = f"{settings.llm_provider}-embeddings" if dense_vectors else "api-key-required"

    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO policy_documents (filename, content_type, embedding_backend, uploaded_at, chunk_count)
        VALUES (?, ?, ?, ?, ?)
        """,
        (filename, content_type, backend, now, len(chunks)),
    )
    doc_id = cur.lastrowid

    for idx, ch in enumerate(chunks):
        vec_json = json.dumps(dense_vectors[idx]) if dense_vectors else "[]"
        conn.execute(
            """
            INSERT INTO policy_chunks (document_id, chunk_index, section_ref, heading, content, token_count, embedding_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_id,
                ch["chunk_index"],
                ch["section_ref"],
                ch["heading"],
                ch["content"],
                ch["token_count"],
                vec_json,
            ),
        )

    conn.commit()
    row = conn.execute("SELECT * FROM policy_documents WHERE id = ?", (doc_id,)).fetchone()
    return dict(row)


def reembed_pending_policies(conn: sqlite3.Connection) -> None:
    """Embed any stored policy chunks lacking external embeddings when an API provider is active."""
    settings = get_settings()
    if not settings.has_external_llm:
        return
    docs = conn.execute(
        "SELECT id FROM policy_documents WHERE embedding_backend IN ('api-key-required', 'local-tfidf')"
    ).fetchall()
    for doc in docs:
        chunks = conn.execute(
            "SELECT id, heading, content FROM policy_chunks WHERE document_id = ? ORDER BY chunk_index ASC",
            (doc["id"],),
        ).fetchall()
        if not chunks:
            continue
        vectors = _embed_external([f"{c['heading']}\n{c['content']}" for c in chunks], settings)
        if not vectors:
            continue
        for c, vec in zip(chunks, vectors):
            conn.execute(
                "UPDATE policy_chunks SET embedding_json = ? WHERE id = ?",
                (json.dumps(vec), c["id"]),
            )
        conn.execute(
            "UPDATE policy_documents SET embedding_backend = ? WHERE id = ?",
            (f"{settings.llm_provider}-embeddings", doc["id"]),
        )
    conn.commit()


def delete_policy_document(conn: sqlite3.Connection, doc_id: int) -> bool:
    """Remove a policy document from SQLite."""
    cur = conn.execute("DELETE FROM policy_documents WHERE id = ?", (doc_id,))
    if cur.rowcount == 0:
        return False
    conn.commit()
    return True


def _cosine_dense(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(0.0, dot / (na * nb))


def retrieve_chunks(
    conn: sqlite3.Connection,
    query: str,
    *,
    top_k: int | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    """Dense vector cosine similarity retrieval over SQLite policy chunks using configured embeddings."""
    settings = get_settings()
    if not settings.has_external_llm:
        return []

    k = top_k if top_k is not None else settings.rag_top_k
    threshold = min_score if min_score is not None else settings.rag_min_score

    rows = conn.execute(
        """
        SELECT pc.id, pc.document_id, pc.chunk_index, pc.section_ref, pc.heading,
               pc.content, pc.embedding_json, pd.filename, pd.embedding_backend
        FROM policy_chunks pc
        JOIN policy_documents pd ON pd.id = pc.document_id
        """
    ).fetchall()
    if not rows:
        return []

    ext = _embed_external([query], settings)
    if not ext:
        return []
    query_dense = ext[0]

    results: list[dict[str, Any]] = []
    for r in rows:
        stored_vec = json.loads(r["embedding_json"] or "[]")
        if not isinstance(stored_vec, list) or not stored_vec:
            continue
        vec_sim = _cosine_dense(query_dense, stored_vec)
        if vec_sim >= threshold:
            results.append(
                {
                    "chunk_id": r["id"],
                    "document_id": r["document_id"],
                    "filename": r["filename"],
                    "section_ref": r["section_ref"],
                    "heading": r["heading"],
                    "content": r["content"],
                    "embedding_backend": r["embedding_backend"],
                    "vec_sim": vec_sim,
                    "score": round(vec_sim, 3),
                }
            )

    results.sort(key=lambda x: x["score"], reverse=True)
    # Keep only chunks close to the top hit so unrelated policy sections are omitted.
    if results:
        cutoff = max(threshold, results[0]["score"] * 0.85)
        results = [r for r in results if r["score"] >= cutoff]
    return results[:k]

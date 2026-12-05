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


def _compute_idf(docs_tokens: list[list[str]]) -> dict[str, float]:
    n_docs = max(len(docs_tokens), 1)
    df: Counter[str] = Counter()
    for toks in docs_tokens:
        df.update(set(toks))
    return {term: math.log((n_docs + 1) / (freq + 1)) + 1.0 for term, freq in df.items()}


def _build_sparse_vector(tokens: list[str], idf: dict[str, float]) -> dict[str, float]:
    terms = tokens + _char_trigrams(tokens)
    tf = Counter(terms)
    vec: dict[str, float] = {}
    for term, count in tf.items():
        weight = (1.0 + math.log(count)) * idf.get(term, 1.0)
        vec[term] = weight
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: round(v / norm, 6) for k, v in vec.items()}


def _reindex_local_tfidf(conn: sqlite3.Connection) -> None:
    """Recompute L2-normalized TF-IDF sparse vectors for all local-tfidf policy chunks."""
    rows = conn.execute(
        """
        SELECT pc.id, pc.heading, pc.content
        FROM policy_chunks pc
        JOIN policy_documents pd ON pd.id = pc.document_id
        WHERE pd.embedding_backend = 'local-tfidf'
        """
    ).fetchall()
    if not rows:
        return
    docs_terms = [
        tokenize(f"{r['heading']} {r['content']}") + _char_trigrams(tokenize(f"{r['heading']} {r['content']}"))
        for r in rows
    ]
    idf = _compute_idf(docs_terms)
    for r in rows:
        toks = tokenize(f"{r['heading']} {r['content']}")
        vec = _build_sparse_vector(toks, idf)
        conn.execute(
            "UPDATE policy_chunks SET embedding_json = ? WHERE id = ?",
            (json.dumps(vec), r["id"]),
        )


def ingest_policy_document(
    conn: sqlite3.Connection,
    filename: str,
    raw_bytes: bytes,
) -> dict[str, Any]:
    """Extract, chunk, embed, and store a policy document in SQLite for RAG retrieval."""
    text, content_type = extract_text_from_file(filename, raw_bytes)
    chunks = chunk_document(text)
    if not chunks:
        raise ValueError("Uploaded document contained no readable text.")

    settings = get_settings()
    chunk_texts = [f"{c['heading']}\n{c['content']}" for c in chunks]
    dense_vectors = _embed_external(chunk_texts, settings)
    backend = f"{settings.llm_provider}-embeddings" if dense_vectors else "local-tfidf"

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
        vec_json = json.dumps(dense_vectors[idx]) if dense_vectors else "{}"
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

    if backend == "local-tfidf":
        _reindex_local_tfidf(conn)

    conn.commit()
    row = conn.execute("SELECT * FROM policy_documents WHERE id = ?", (doc_id,)).fetchone()
    return dict(row)


def delete_policy_document(conn: sqlite3.Connection, doc_id: int) -> bool:
    """Remove a policy document and reindex remaining local-tfidf vectors."""
    cur = conn.execute("DELETE FROM policy_documents WHERE id = ?", (doc_id,))
    if cur.rowcount == 0:
        return False
    _reindex_local_tfidf(conn)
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


def _cosine_sparse(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    return max(0.0, sum(val * b.get(term, 0.0) for term, val in a.items()))


def retrieve_chunks(
    conn: sqlite3.Connection,
    query: str,
    *,
    top_k: int | None = None,
    min_score: float | None = None,
) -> list[dict[str, Any]]:
    """Hybrid Vector Cosine + BM25 Reciprocal Rank Fusion retrieval over SQLite policy chunks."""
    settings = get_settings()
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

    query_tokens = tokenize(query)
    if not query_tokens:
        return []

    # Prepare local TF-IDF query vector for sparse chunks
    corpus_terms = [
        tokenize(f"{r['heading']} {r['content']}") + _char_trigrams(tokenize(f"{r['heading']} {r['content']}"))
        for r in rows
    ]
    idf = _compute_idf(corpus_terms)
    query_sparse = _build_sparse_vector(query_tokens, idf)

    # Optionally compute dense query vector if any stored chunk uses external embeddings
    uses_external = any(r["embedding_backend"] != "local-tfidf" for r in rows)
    query_dense: list[float] | None = None
    if uses_external:
        ext = _embed_external([query], settings)
        if ext:
            query_dense = ext[0]

    # BM25 parameters
    n_docs = len(rows)
    avg_len = sum(max(len(t), 1) for t in corpus_terms) / max(n_docs, 1)
    k1 = 1.5
    b = 0.75
    q_set = set(query_tokens)

    scored: list[dict[str, Any]] = []
    for idx, r in enumerate(rows):
        doc_tokens = tokenize(f"{r['heading']} {r['content']}")
        body_tokens = tokenize(r["content"])
        doc_tf = Counter(doc_tokens)
        doc_len = max(len(doc_tokens), 1)
        exact_overlap = len(q_set.intersection(doc_tokens))

        # BM25 score (dampen tiny header/metadata-only chunks so substantive sections rank first)
        bm25 = 0.0
        for qt in q_set:
            f = doc_tf.get(qt, 0)
            if f > 0:
                term_idf = idf.get(qt, 1.0)
                bm25 += term_idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * (doc_len / avg_len)))
        if len(body_tokens) < 12:
            bm25 *= len(body_tokens) / 12.0

        # Vector cosine score
        stored_vec = json.loads(r["embedding_json"] or "{}")
        if isinstance(stored_vec, list) and query_dense is not None:
            vec_sim = _cosine_dense(query_dense, stored_vec)
        elif isinstance(stored_vec, dict):
            vec_sim = _cosine_sparse(query_sparse, stored_vec)
        else:
            vec_sim = 0.0

        # Heading boost when query explicitly names concepts in section title
        heading_tokens = set(tokenize(r["heading"]))
        heading_overlap = len(q_set.intersection(heading_tokens))

        scored.append(
            {
                "chunk_id": r["id"],
                "document_id": r["document_id"],
                "filename": r["filename"],
                "section_ref": r["section_ref"],
                "heading": r["heading"],
                "content": r["content"],
                "embedding_backend": r["embedding_backend"],
                "vec_sim": vec_sim,
                "bm25": bm25,
                "exact_overlap": exact_overlap,
                "heading_overlap": heading_overlap,
                "body_len": len(body_tokens),
            }
        )

    # Reciprocal Rank Fusion across vector ranking and BM25 ranking
    by_vec = sorted(range(len(scored)), key=lambda i: scored[i]["vec_sim"], reverse=True)
    by_bm25 = sorted(range(len(scored)), key=lambda i: scored[i]["bm25"], reverse=True)
    vec_rank = {idx: rank for rank, idx in enumerate(by_vec, start=1)}
    bm25_rank = {idx: rank for rank, idx in enumerate(by_bm25, start=1)}

    results: list[dict[str, Any]] = []
    for i, item in enumerate(scored):
        # Require at least one lexical or meaningful vector match so irrelevant questions fail safely.
        if item["exact_overlap"] == 0 and item["vec_sim"] < 0.22:
            continue
        rrf = (1.0 / (60 + vec_rank[i])) + (1.0 / (60 + bm25_rank[i]))
        bm25_norm = min(1.0, item["bm25"] / 5.0)
        body_factor = 0.55 if item["body_len"] < 12 else 1.0
        combined = min(
            1.0,
            body_factor * (0.50 * item["vec_sim"] + 0.35 * bm25_norm + 0.15 * min(1.0, item["heading_overlap"] * 0.5) + rrf),
        )
        if combined >= threshold:
            item["score"] = round(combined, 3)
            results.append(item)

    results.sort(key=lambda x: x["score"], reverse=True)
    if results:
        ratio = 0.88 if results[0]["score"] >= 0.70 else 0.78
        cutoff = max(threshold, results[0]["score"] * ratio)
        results = [r for r in results if r["score"] >= cutoff]
    return results[:k]

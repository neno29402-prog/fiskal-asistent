"""
Brza provjera da uvoz radi: vektorska pretraga iz komandne linije.

    python search_test.py "sto ako fiskalizacija racuna ne uspije"
"""

import os
import sys

import httpx
import numpy as np
import psycopg
from dotenv import load_dotenv
from pgvector.psycopg import register_vector

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://fiskal:fiskal@localhost:5432/fiskal")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "nomic-embed-text")

question = " ".join(sys.argv[1:]) or "sto je JIR"
r = httpx.post(f"{OLLAMA_URL}/api/embed",
               json={"model": EMBED_MODEL, "input": [f"search_query: {question}"]}, timeout=60)
r.raise_for_status()
qvec = r.json()["embeddings"][0]

with psycopg.connect(DATABASE_URL) as conn:
    register_vector(conn)
    rows = conn.execute(
        """
        SELECT d.filename, c.page, 1 - (c.embedding <=> %s) AS score, left(c.content, 200)
        FROM chunks c JOIN documents d ON d.id = c.document_id
        ORDER BY c.embedding <=> %s
        LIMIT 5
        """,
        (np.array(qvec), np.array(qvec)),
    ).fetchall()

print(f"Pitanje: {question}\n")
for fname, page, score, preview in rows:
    where = f"{fname}, str. {page}" if page else fname
    print(f"[{score:.3f}] {where}\n    {preview.replace(chr(10), ' ')}...\n")

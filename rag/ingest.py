"""
Fiskal Asistent - uvoz dokumenata u pgvector.

Cita PDF/TXT/MD datoteke iz mape, dijeli ih na chunkove, racuna embeddinge
preko Ollame i sprema ih u PostgreSQL. Nepromijenjene datoteke preskace
(provjera po SHA-256), a promijenjene ponovno uvozi.

Pokretanje:
    python ingest.py ../docs
    python ingest.py ../docs --force      # ponovno uvezi sve
"""

import argparse
import hashlib
import os
import re
import sys
from pathlib import Path

import httpx
import psycopg
from dotenv import load_dotenv
from pgvector.psycopg import register_vector
from pypdf import PdfReader

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://fiskal:fiskal@localhost:5432/fiskal")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.getenv("EMBED_MODEL", "bge-m3")
CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "1000"))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "200"))
EMBED_BATCH = 16
SUPPORTED = {".pdf", ".txt", ".md"}


# ---------- citanje datoteka ----------

def read_pages(path: Path) -> list[tuple[int | None, str]]:
    """Vraca listu (broj_stranice, tekst). Za TXT/MD stranica je None."""
    if path.suffix.lower() == ".pdf":
        reader = PdfReader(str(path))
        return [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
    return [(None, path.read_text(encoding="utf-8", errors="replace"))]


def clean(text: str) -> str:
    text = text.replace("­", "")              # meke crtice iz PDF-a
    text = re.sub(r"(\w) ?-\n(\w)", r"\1\2", text)  # spoji rastavljene rijeci ("pri -\nstupa")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------- chunking ----------

def split_text(text: str, size: int, overlap: int) -> list[str]:
    """Dijeli tekst na dijelove ~size znakova s preklapanjem.
    Pokusava rezati na granici odlomka ili recenice, ne usred rijeci."""
    chunks, start, n = [], 0, len(text)
    while start < n:
        end = min(start + size, n)
        if end < n:
            window = text[start:end]
            cut = max(window.rfind("\n\n"), window.rfind(". "), window.rfind("\n"))
            if cut > size * 0.5:                   # ne reži prerano
                end = start + cut + 1
        chunk = text[start:end].strip()
        if len(chunk) > 50:                        # preskoci sitne ostatke
            chunks.append(chunk)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def chunk_document(pages: list[tuple[int | None, str]]) -> list[tuple[int | None, str]]:
    out = []
    for page_no, raw in pages:
        for c in split_text(clean(raw), CHUNK_SIZE, CHUNK_OVERLAP):
            out.append((page_no, c))
    return out


# ---------- embeddingi ----------

def embed(client: httpx.Client, texts: list[str]) -> list[list[float]]:
    # nomic-embed-text ocekuje prefiks za dokumente; bge-m3 ne
    prefix = "search_document: " if "nomic" in EMBED_MODEL else ""
    inputs = [prefix + t for t in texts]
    r = client.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": inputs})
    r.raise_for_status()
    return r.json()["embeddings"]


# ---------- baza ----------

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def ingest_file(conn, client, path: Path, force: bool) -> None:
    digest = sha256_of(path)
    row = conn.execute("SELECT id, sha256 FROM documents WHERE filename = %s", (path.name,)).fetchone()
    if row and row[1] == digest and not force:
        print(f"  = {path.name} (nepromijenjeno, preskacem)")
        return

    pages = read_pages(path)
    chunks = chunk_document(pages)
    if not chunks:
        print(f"  ! {path.name}: nema teksta (skenirani PDF? treba OCR)")
        return

    vectors = []
    for i in range(0, len(chunks), EMBED_BATCH):
        batch = [c for _, c in chunks[i:i + EMBED_BATCH]]
        vectors.extend(embed(client, batch))
        print(f"    embedding {min(i + EMBED_BATCH, len(chunks))}/{len(chunks)}", end="\r")

    with conn.transaction():
        if row:
            conn.execute("DELETE FROM documents WHERE id = %s", (row[0],))  # CASCADE brise chunkove
        doc_id = conn.execute(
            "INSERT INTO documents (filename, sha256, title) VALUES (%s, %s, %s) RETURNING id",
            (path.name, digest, path.stem),
        ).fetchone()[0]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO chunks (document_id, chunk_index, page, content, embedding) "
                "VALUES (%s, %s, %s, %s, %s)",
                [(doc_id, i, p, c, v) for i, ((p, c), v) in enumerate(zip(chunks, vectors))],
            )
    print(f"  + {path.name}: {len(chunks)} chunkova" + " " * 20)


def ensure_dimension(conn, client) -> None:
    """Ako se promijenio model za embeddinge (npr. nomic 768 -> bge-m3 1024),
    prilagodi stupac u bazi i obrisi stare vektore (moraju se ponovno izracunati)."""
    dim = len(embed(client, ["test"])[0])
    current = conn.execute(
        "SELECT atttypmod FROM pg_attribute "
        "WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'"
    ).fetchone()[0]
    if current == dim:
        return
    print(f"Model {EMBED_MODEL} ima {dim} dimenzija (baza: {current}) - prilagodjavam bazu i brisem stare vektore...")
    with conn.transaction():
        conn.execute("DROP INDEX IF EXISTS chunks_embedding_idx")
        conn.execute("TRUNCATE documents CASCADE")
        conn.execute(f"ALTER TABLE chunks ALTER COLUMN embedding TYPE vector({dim})")
        conn.execute("CREATE INDEX chunks_embedding_idx ON chunks USING hnsw (embedding vector_cosine_ops)")


def main() -> None:
    ap = argparse.ArgumentParser(description="Uvoz dokumenata u Fiskal Asistent")
    ap.add_argument("folder", type=Path, help="mapa s PDF/TXT/MD datotekama")
    ap.add_argument("--force", action="store_true", help="ponovno uvezi i nepromijenjene datoteke")
    args = ap.parse_args()

    files = sorted(p for p in args.folder.rglob("*") if p.suffix.lower() in SUPPORTED)
    if not files:
        sys.exit(f"Nema PDF/TXT/MD datoteka u {args.folder}")

    with psycopg.connect(DATABASE_URL, autocommit=True) as conn, httpx.Client(timeout=120) as client:
        register_vector(conn)
        ensure_dimension(conn, client)
        print(f"Uvozim {len(files)} datoteka (model: {EMBED_MODEL})")
        for f in files:
            try:
                ingest_file(conn, client, f, args.force)
            except Exception as e:  # jedna losa datoteka ne rusi cijeli uvoz
                print(f"  ! {f.name}: {e}")
        n_docs = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        n_chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        print(f"Gotovo. U bazi: {n_docs} dokumenata, {n_chunks} chunkova.")


if __name__ == "__main__":
    main()

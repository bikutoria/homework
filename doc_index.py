"""Document search for TODO 1: chunk the files in data/docs/, embed them, store them in Chroma, search.

    python doc_index.py            # (re)build the index in data/chroma/ (collection "docs")
    python doc_index.py "query"    # try a search from the command line

Chunking, and why:
  * Split on structure first. Articles (Markdown) are split at their headings, papers (PDF) page by
    page, tracking the last numbered section heading seen ("3.2 Results"). So every chunk knows the
    section (and page) it came from, which is what an answer has to cite.
  * Then pack paragraphs into chunks of about 150 words, never crossing a section, with one
    sentence of overlap. 150 words stays inside the embedding model's 256-token window (longer text
    would be silently cut off), and is long enough to hold a claim together with its context.
  * Header lines (source URL, author, dates) are kept as metadata, not embedded as text.

Embeddings: Chroma's built-in all-MiniLM-L6-v2, run locally: no API key, no cost, same model as
the video index.
"""

import re
import sys
from pathlib import Path

import chromadb
import pypdf

HERE = Path(__file__).resolve().parent
DOCS = HERE / "data" / "docs"
DB = HERE / "data" / "chroma"
COLLECTION = "docs"
CHUNK_WORDS = 150
MAX_DISTANCE = 0.65  # cosine distance. Measured: on-topic questions 0.19-0.39, off-topic 0.77-0.89,
                     # so weaker matches are dropped and "nothing found" really means that

SENT = re.compile(r"(?<=[.!?])\s+")


def collection():
    client = chromadb.PersistentClient(path=str(DB))
    return client.get_or_create_collection(COLLECTION, metadata={"hnsw:space": "cosine"})


# ------------------------------------------------------------------ reading files into sections

def read_markdown(path: Path) -> tuple[dict, list[tuple[str, str]]]:
    """Return (metadata, [(section, text)]). Header lines before '---' become metadata."""
    text = path.read_text()
    meta = {"title": path.stem, "url": ""}
    head, _, body = text.partition("\n---\n")
    if not body:
        head, body = "", text
    for line in head.splitlines():
        if line.startswith("# "):
            meta["title"] = line[2:].strip()
        elif ":" in line:
            k, v = line.split(":", 1)
            if k.strip().lower() in ("source", "author", "published", "publisher"):
                meta["url" if k.strip().lower() == "source" else k.strip().lower()] = v.strip()
    has_md_headings = bool(re.search(r"^#{1,6} ", body, re.M))
    sections, current, buf = [], "Introduction", []
    for para in re.split(r"\n\s*\n", body):
        p = para.strip()
        if not p:
            continue
        m = re.match(r"^#{1,6}\s+(.*)", p)
        # OCR'd pages have no '#': treat a short line with no end punctuation as a heading
        looks_like_heading = (not has_md_headings and len(p) < 90 and "\n" not in p
                              and not re.search(r"[.,:;!?\"”)]$", p) and not p.startswith(("•", "-", "*")))
        if m or looks_like_heading:
            if buf:
                sections.append((current, "\n\n".join(buf)))
            current, buf = (m.group(1) if m else p).strip("* "), []
        else:
            buf.append(p)
    if buf:
        sections.append((current, "\n\n".join(buf)))
    return meta, sections


def pdf_source(path: Path) -> str:
    m = re.match(r"arxiv-([\d.]+)", path.stem)
    if m:
        return f"https://arxiv.org/abs/{m.group(1)}"
    m = re.match(r"acl-(\d{4})-(.+)-(\d+)$", path.stem)
    if m:
        return f"https://aclanthology.org/{m.group(1)}.{m.group(2).replace('-', '.', 1) if 'findings' in m.group(2) else m.group(2)}.{m.group(3)}/"
    return ""


HEADING = re.compile(r"^(\d{1,2}(?:\.\d{1,2})*)\.?\s+([A-Z][A-Za-z][^\n]{2,70})$")  # "3.2 Results", not "2023 Smith"


def read_pdf(path: Path) -> tuple[dict, list[tuple[str, str]]]:
    """Return (metadata, [(section, text)]): one entry per page, labelled 'p. N, <section>'."""
    reader = pypdf.PdfReader(str(path))
    first = (reader.pages[0].extract_text() or "").strip()
    title = (reader.metadata.title if reader.metadata and reader.metadata.title else "") or first.split("\n")[0]
    meta = {"title": title.strip(), "url": pdf_source(path)}
    sections, current = [], "Abstract"
    for n, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""
        for line in text.splitlines():
            m = HEADING.match(line.strip())
            if m:
                current = f"{m.group(1)} {m.group(2).strip()}"
        text = re.sub(r"-\n(?=[a-z])", "", text)        # re-join hyphenated words
        text = re.sub(r"(?<![.!?:])\n(?!\n)", " ", text)  # re-join wrapped lines
        if text.strip():
            sections.append((f"p. {n}, {current}", text.strip()))
        if re.search(r"^\s*References\s*$", page.extract_text() or "", re.M):
            current = "References"
    return meta, sections


# ------------------------------------------------------------------ chunking

def chunk(text: str) -> list[str]:
    sentences = [s.strip() for s in SENT.split(re.sub(r"\s+", " ", text)) if s.strip()]
    chunks, cur, words = [], [], 0
    for s in sentences:
        cur.append(s)
        words += len(s.split())
        if words >= CHUNK_WORDS:
            chunks.append(" ".join(cur))
            cur, words = [cur[-1]], len(cur[-1].split())  # one sentence of overlap
    if cur and (not chunks or len(cur) > 1):
        chunks.append(" ".join(cur))
    return chunks


def build() -> None:
    client = chromadb.PersistentClient(path=str(DB))
    try:
        client.delete_collection(COLLECTION)
    except Exception:
        pass
    col = collection()
    total = 0
    files = sorted(p for p in DOCS.iterdir() if p.suffix.lower() in (".md", ".pdf"))
    for path in files:
        meta, sections = read_pdf(path) if path.suffix.lower() == ".pdf" else read_markdown(path)
        ids, docs, metas = [], [], []
        for section, text in sections:
            if section.endswith("References"):
                continue  # bibliography lists match everything and answer nothing
            for piece in chunk(text):
                ids.append(f"{path.name}#{len(ids):04d}")
                docs.append(f"{meta['title']} - {section}\n{piece}")  # title + section embedded too
                metas.append({"file": path.name, "title": meta["title"], "url": meta.get("url", ""),
                              "section": section})
        for b in range(0, len(ids), 500):
            col.add(ids=ids[b:b + 500], documents=docs[b:b + 500], metadatas=metas[b:b + 500])
        total += len(ids)
        print(f"{len(ids):4d} chunks  {path.name}")
    print(f"\nIndexed {total} chunks from {len(files)} documents -> {DB}")


def search(query: str, k: int = 5) -> str:
    col = collection()
    if col.count() == 0:
        return "Document search error: the index is empty. Run: python doc_index.py"
    res = col.query(query_texts=[query], n_results=k)
    hits = []
    for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
        doc = doc.split("\n", 1)[-1]  # drop the title line we embedded
        if dist > MAX_DISTANCE:
            continue
        hits.append(
            f"[{len(hits) + 1}] File: {meta['file']}\n"
            f"Title: {meta['title']}\n"
            f"Section: {meta['section']}\n"
            f"Source URL: {meta['url'] or '(local file)'}\n"
            f"Passage: \"{doc}\""
        )
    return "\n\n".join(hits) if hits else "No matching passages found in the documents."


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(search(" ".join(sys.argv[1:])))
    else:
        build()

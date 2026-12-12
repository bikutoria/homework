"""Video (podcast) search for TODO 2: index the timestamped transcripts in data/videos/ and search them.

Build the index once (and again whenever transcripts change):

    python video_index.py            # builds data/chroma/
    python video_index.py "query"    # try a search from the command line

Chunking: a transcript is a list of sentence-sized segments, each with its start time. We group
consecutive segments into windows of about 45 seconds (~120 words) and start each new window with
the last segment of the one before (a small overlap), so an idea that crosses a boundary is still
found whole. Why 45 s:
  * one sentence alone is too short to match a question well ("Yes, exactly." matches nothing),
    while whole minutes mix several topics and blur the embedding;
  * ~120 words fits comfortably in the embedding model's 256-token window, so nothing is cut off.
Each window is embedded with its podcast name and episode title in front (added after the first
graded run: questions naming a guest, like "What did Tabby Farrar say...", missed her episode,
because guests' names are in the titles, not in what they say).
At search time we go back down to the sentence: inside each matching window we pick the sentence
closest to the query, so the link opens at the moment the thing was said, not at the window start.

Embeddings: Chroma's built-in all-MiniLM-L6-v2, which runs locally (no API key, no cost).
"""

import json
import sys
from pathlib import Path

import chromadb

HERE = Path(__file__).resolve().parent
VIDEOS = HERE / "data" / "videos"
DB = HERE / "data" / "chroma"
COLLECTION = "videos"
WINDOW_SECONDS = 45
MAX_DISTANCE = 0.65  # cosine distance. Measured: on-topic questions 0.31-0.53, off-topic 0.70-0.84,
                     # so weaker matches are dropped and "nothing found" really means that


def collection():
    client = chromadb.PersistentClient(path=str(DB))
    return client.get_or_create_collection(COLLECTION, metadata={"hnsw:space": "cosine"})


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def windows(segments: list[dict]) -> list[list[dict]]:
    out, cur = [], []
    for seg in segments:
        cur.append(seg)
        if seg["end"] - cur[0]["start"] >= WINDOW_SECONDS:
            out.append(cur)
            cur = [seg]  # overlap: the next window starts with this window's last sentence
    if len(cur) > 1 or (cur and not out):
        out.append(cur)
    return out


def build() -> None:
    client = chromadb.PersistentClient(path=str(DB))
    try:
        client.delete_collection(COLLECTION)
    except Exception:
        pass
    col = collection()
    total = 0
    for path in sorted(VIDEOS.glob("*.json")):
        ep = json.loads(path.read_text())
        ids, docs, metas = [], [], []
        for i, win in enumerate(windows(ep["segments"])):
            ids.append(f"{ep['id']}-{i:04d}")
            # Embed the podcast and episode title with the words: titles carry guest names and topics
            # ("with Tabby Farrar") that the speakers rarely say. Search shows the words alone.
            docs.append(f"{ep['podcast']}: {ep['title']}\n" + " ".join(s["text"] for s in win))
            metas.append({
                "episode": ep["id"], "podcast": ep["podcast"], "title": ep["title"],
                "page": ep.get("page") or "", "audio_url": ep["audio_url"],
                "start": win[0]["start"], "end": win[-1]["end"],
                # the sentences, so search can point at the exact one
                "sentences": json.dumps([{"start": s["start"], "text": s["text"]} for s in win]),
            })
        for b in range(0, len(ids), 500):
            col.add(ids=ids[b:b + 500], documents=docs[b:b + 500], metadatas=metas[b:b + 500])
        total += len(ids)
        print(f"{ep['id']}  {len(ids):4d} windows  {ep['title']}")
    print(f"\nIndexed {total} windows from {len(list(VIDEOS.glob('*.json')))} episodes -> {DB}")


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def search(query: str, k: int = 5) -> str:
    col = collection()
    if col.count() == 0:
        return "Video search error: the index is empty. Run: python video_index.py"
    res = col.query(query_texts=[query], n_results=k * 2)
    embed = col._embedding_function  # same model as the index, to pick the best sentence
    qvec = embed([query])[0]
    hits, seen = [], set()
    for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
        doc = doc.split("\n", 1)[-1]  # drop the title line we embedded
        if dist > MAX_DISTANCE:
            continue
        sentences = json.loads(meta["sentences"])
        vecs = embed([s["text"] for s in sentences])
        best = max(zip(sentences, vecs), key=lambda sv: _cosine(qvec, sv[1]))[0]
        key = (meta["episode"], int(best["start"]))
        if key in seen:  # overlapping windows can point at the same sentence
            continue
        seen.add(key)
        hits.append(
            f"[{len(hits) + 1}] Podcast: {meta['podcast']}\n"
            f"Episode: {meta['title']}\n"
            f"Start time: {clock(best['start'])}\n"
            f"Link to this moment: {meta['audio_url']}#t={int(best['start'])}\n"
            f"Episode page: {meta['page']}\n"
            f"Exact words at {clock(best['start'])}: \"{best['text']}\"\n"
            f"Transcript {clock(meta['start'])}-{clock(meta['end'])}, one sentence per line with its start "
            f"(to quote another sentence, link to {meta['audio_url']}#t=<its seconds>):\n"
            + "\n".join(f"  [{clock(x['start'])} | t={int(x['start'])}] {x['text']}" for x in sentences)
        )
        if len(hits) == k:
            break
    return "\n\n".join(hits) if hits else "No matching moments found in the podcast transcripts."


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print(search(" ".join(sys.argv[1:])))
    else:
        build()

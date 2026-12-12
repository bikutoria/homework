"""Step 2 of transcript prep: download each resolved episode and transcribe it with Cohere Transcribe 2
(via OpenRouter's OpenAI-compatible /audio/transcriptions endpoint).

Reads prep/episodes.json (from resolve_episodes.py), skips episodes that didn't resolve, and writes
one JSON per episode to data/videos/<id>.json with timestamped segments:

    {"id", "podcast", "title", "page", "audio_url", "published", "duration",
     "segments": [{"start": 12.3, "end": 17.9, "text": "...", "link": "<audio_url>#t=12"}]}

Re-running skips episodes already transcribed. Needs ffmpeg and OPENROUTER_API_KEY (environment or .env).

    python3 prep/transcribe.py            # all
    python3 prep/transcribe.py ep01 ep07  # just these
"""

import json
import os
import subprocess
import sys
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EPISODES = ROOT / "prep" / "episodes.json"
AUDIO = ROOT / "prep" / "audio"
OUT = ROOT / "data" / "videos"
CHUNK_SECONDS = 5 * 60  # short pieces: OpenRouter notes upstream providers time out after ~60 s per request
MODEL = "cohere/transcribe-2"
API = "https://openrouter.ai/api/v1/audio/transcriptions"
UA = {"User-Agent": "Mozilla/5.0 (podcast-transcript-prep)"}


def load_key() -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "")
    env = ROOT / ".env"
    if not key and env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith("OPENROUTER_API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not key:
        sys.exit("OPENROUTER_API_KEY is not set: export it or add it to starter/.env")
    return key


KEY = load_key()


def download(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 0:
        return
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    tmp.rename(dest)


def split(src: Path, workdir: Path) -> list[Path]:
    """Re-encode to small mono MP3 and cut into CHUNK_SECONDS pieces."""
    workdir.mkdir(exist_ok=True)
    if not list(workdir.glob("part_*.mp3")):
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", "16000",
             "-b:a", "32k", "-f", "segment", "-segment_time", str(CHUNK_SECONDS), "-reset_timestamps", "1",
             str(workdir / "part_%03d.mp3")],
            check=True,
        )
    return sorted(workdir.glob("part_*.mp3"))


def whisper(path: Path) -> dict:
    boundary = uuid.uuid4().hex
    fields = {"model": MODEL, "response_format": "verbose_json", "timestamp_granularities[]": "word"}
    body = b""
    for k, v in fields.items():
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
             f"Content-Type: audio/mpeg\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        API, data=body, method="POST",
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.loads(r.read())
        except Exception as e:
            err = e.read().decode()[:300] if hasattr(e, "read") else str(e)
            if attempt == 2:
                raise RuntimeError(f"Transcription failed on {path.name}: {err}") from e


def sentences(res: dict) -> list[dict]:
    """Cohere returns one segment per request, so build sentence-sized segments from word timestamps:
    end a segment at . ? ! once it has a few words, or force a break after ~30 s."""
    words = res.get("words") or []
    if not words:
        return [{"start": s["start"], "end": s["end"], "text": s["text"].strip()} for s in res.get("segments", [])]
    out, cur = [], []
    for w in words:
        cur.append(w)
        text = w["word"].strip()
        if (text.endswith((".", "?", "!")) and len(cur) >= 4) or w["end"] - cur[0]["start"] > 30:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return [{"start": c[0]["start"], "end": c[-1]["end"],
             "text": " ".join(x["word"].strip() for x in c)} for c in out]


def transcribe(ep: dict) -> str:
    out = OUT / f"{ep['id']}.json"
    if out.exists():
        return f"skip {ep['id']} (already done)"
    mp3 = AUDIO / f"{ep['id']}.mp3"
    download(ep["mp3"], mp3)
    parts = split(mp3, AUDIO / ep["id"])
    segments, offset = [], 0.0
    for part in parts:
        cache = part.with_suffix(".json")  # keep each paid-for piece, so a retry never pays twice
        if cache.exists():
            res = json.loads(cache.read_text())
        else:
            res = whisper(part)
            cache.write_text(json.dumps(res))
        for s in sentences(res):
            start = round(offset + s["start"], 2)
            segments.append({
                "start": start,
                "end": round(offset + s["end"], 2),
                "text": s["text"].strip(),
                "link": f"{ep['mp3']}#t={int(start)}",
            })
        offset += float(res.get("duration") or CHUNK_SECONDS)
    out.write_text(json.dumps({
        "id": ep["id"], "podcast": ep["podcast"], "title": ep["feed_title"], "page": ep.get("page"),
        "audio_url": ep["mp3"], "published": ep.get("published"), "duration": round(offset, 1),
        "segments": segments,
    }, indent=2, ensure_ascii=False))
    return f"done {ep['id']}  {offset / 60:5.1f} min  {len(segments):4d} segments  {ep['feed_title']}"


def main() -> None:
    AUDIO.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    eps = [e for e in json.loads(EPISODES.read_text()) if "mp3" in e]
    if sys.argv[1:]:
        eps = [e for e in eps if e["id"] in sys.argv[1:]]
    print(f"{len(eps)} episodes to transcribe")
    failed = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(transcribe, e): e for e in eps}
        for f, e in futures.items():
            try:
                print(f.result(), flush=True)
            except Exception as ex:
                failed.append(e["id"])
                print(f"FAIL {e['id']}: {ex}", flush=True)
    print(f"\nFinished. Failed: {failed or 'none'}. Re-run to retry failures.")


if __name__ == "__main__":
    main()

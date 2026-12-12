"""Step 1 of transcript prep: turn each row of the podcast CSV into a direct MP3 URL.

For every row we find the show's public RSS feed (iTunes Search API), then match the episode
by title and take its <enclosure> MP3. Writes prep/episodes.json, which transcribe.py reads.

    python prep/resolve_episodes.py "/path/to/Podcast Recommendations.csv"
"""

import csv
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from difflib import SequenceMatcher
from pathlib import Path

OUT = Path(__file__).parent / "episodes.json"
UA = {"User-Agent": "Mozilla/5.0 (podcast-transcript-prep)"}

# Feeds that the iTunes search gets wrong or can't find; fill in by hand if needed.
FEED_OVERRIDES: dict[str, str] = {}


def get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
        return r.read()


def norm(s: str) -> str:
    s = s.lower().replace("’", "'")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def similarity(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if a and (a in b or b in a):
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def apple_show_id(link: str) -> str | None:
    m = re.search(r"podcasts\.apple\.com/.*/id(\d+)", link)
    return m.group(1) if m else None


def find_feed(podcast: str, link: str) -> str | None:
    if podcast in FEED_OVERRIDES:
        return FEED_OVERRIDES[podcast]
    show_id = apple_show_id(link)
    if show_id:
        data = json.loads(get(f"https://itunes.apple.com/lookup?id={show_id}"))
        if data.get("results") and data["results"][0].get("feedUrl"):
            return data["results"][0]["feedUrl"]
    name = re.sub(r"\s+[—-]\s+.*$", "", podcast)  # "Search Off the Record — Google" -> "Search Off the Record"
    q = urllib.parse.urlencode({"term": name, "media": "podcast", "limit": 10})
    data = json.loads(get(f"https://itunes.apple.com/search?{q}"))
    best = max(data.get("results", []), key=lambda r: similarity(name, r.get("collectionName", "")), default=None)
    if best and similarity(name, best.get("collectionName", "")) > 0.6:
        return best.get("feedUrl")
    return None


_feeds: dict[str, list[dict]] = {}


def feed_items(feed_url: str) -> list[dict]:
    if feed_url not in _feeds:
        root = ET.fromstring(get(feed_url))
        items = []
        for it in root.iter("item"):
            enc = it.find("enclosure")
            if enc is None or not (enc.get("type") or "audio").startswith("audio"):
                continue  # e.g. Search Off the Record lists PDF transcripts as separate items
            items.append({
                "title": (it.findtext("title") or "").strip(),
                "mp3": enc.get("url") if enc is not None else None,
                "page": (it.findtext("link") or "").strip(),
                "published": (it.findtext("pubDate") or "").strip(),
            })
        _feeds[feed_url] = items
    return _feeds[feed_url]


def main(csv_path: str) -> None:
    rows = list(csv.DictReader(open(csv_path, encoding="utf-8-sig")))
    out, missing = [], []
    for i, row in enumerate(rows, 1):
        podcast, title, link = row["Podcast name"], row["Episode name"], row["Link"]
        rec = {"id": f"ep{i:02d}", "podcast": podcast, "title": title, "source_link": link}
        try:
            feed = find_feed(podcast, link)
            if not feed:
                raise LookupError("no RSS feed found")
            items = feed_items(feed)
            best = max(items, key=lambda it: similarity(title, it["title"]), default=None)
            score = similarity(title, best["title"]) if best else 0
            if not best or score < 0.6 or not best["mp3"]:
                raise LookupError(f"no matching episode in feed (best: {best and best['title']!r}, {score:.2f})")
            rec.update(feed=feed, feed_title=best["title"], mp3=best["mp3"], page=best["page"] or link,
                       published=best["published"], match=round(score, 2))
            print(f"OK   {rec['id']}  {score:.2f}  {podcast} | {best['title']}")
        except Exception as e:  # keep going; report at the end
            rec["error"] = str(e)
            missing.append(rec)
            print(f"MISS {rec['id']}  {podcast} | {title}  ->  {e}")
        out.append(rec)
    OUT.write_text(json.dumps(out, indent=2, ensure_ascii=False))
    print(f"\n{len(out) - len(missing)}/{len(out)} resolved -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])

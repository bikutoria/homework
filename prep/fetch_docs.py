"""Prep for TODO 1: download the document set into data/docs/.

Papers (arXiv, ACL Anthology) are saved as PDFs. Web articles are fetched and the main text is
extracted to Markdown with its headings kept (so search_docs can cite the section), with a small
header recording the title, source URL and date fetched.

    .venv/bin/python prep/fetch_docs.py "/path/to/Digital PR and AI Search Links.csv"

Re-running skips files that already exist.
"""

import datetime
import re
import sys
import urllib.request
from pathlib import Path

import trafilatura

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "data" / "docs"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def slug(text: str, n: int = 70) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-")


def get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return r.read()


def pdf_url(url: str) -> str | None:
    """arXiv abstract pages and ACL Anthology pages -> their PDF."""
    m = re.match(r"https?://arxiv\.org/(?:abs|pdf)/([\w.]+?)(?:v\d+)?(?:\.pdf)?/?$", url)
    if m:
        return f"https://arxiv.org/pdf/{m.group(1)}"
    m = re.match(r"https?://aclanthology\.org/([\w.-]+?)(?:\.pdf)?/?$", url)
    if m:
        return f"https://aclanthology.org/{m.group(1)}.pdf"
    return None


def paper_name(url: str) -> str:
    m = re.search(r"arxiv\.org/(?:abs|pdf)/([\w.]+)", url)
    if m:
        return f"arxiv-{m.group(1)}"
    return "acl-" + re.search(r"aclanthology\.org/([\w.-]+?)(?:\.pdf)?/?$", url).group(1).replace(".", "-")


def fetch_paper(url: str) -> str:
    dest = DOCS / f"{paper_name(url)}.pdf"
    if dest.exists():
        return f"skip {dest.name}"
    data = get(pdf_url(url))
    if not data.startswith(b"%PDF"):
        raise ValueError("did not get a PDF back")
    dest.write_bytes(data)
    return f"pdf  {dest.name}  ({len(data) // 1024} KB)"


def fetch_article(url: str) -> str:
    html = get(url).decode("utf-8", errors="replace")
    meta = trafilatura.extract_metadata(html)
    title = (meta.title if meta and meta.title else url).strip()
    site = re.sub(r"^www\.", "", urllib.parse.urlparse(url).netloc).split(".")[0]
    dest = DOCS / f"{site}-{slug(title)}.md"
    if dest.exists():
        return f"skip {dest.name}"
    body = trafilatura.extract(html, output_format="markdown", include_tables=True,
                               include_links=False, include_comments=False, favor_precision=True)
    if not body or len(body.split()) < 150:
        raise ValueError(f"extracted only {len(body.split()) if body else 0} words (blocked or JS-only page?)")
    header = [f"# {title}", "", f"Source: {url}"]
    if meta and meta.author:
        header.append(f"Author: {meta.author}")
    if meta and meta.date:
        header.append(f"Published: {meta.date}")
    header += [f"Fetched: {datetime.date.today()}", "", "---", ""]
    dest.write_text("\n".join(header) + body + "\n")
    return f"html {dest.name}  ({len(body.split())} words)"


def main(csv_path: str) -> None:
    DOCS.mkdir(parents=True, exist_ok=True)
    urls = [l.strip().lstrip("﻿") for l in open(csv_path, encoding="utf-8") if l.strip().startswith(("http", "﻿http"))]
    failed = []
    for url in urls:
        try:
            print("OK  ", fetch_paper(url) if pdf_url(url) else fetch_article(url))
        except Exception as e:
            failed.append(url)
            print(f"FAIL {url}  ->  {type(e).__name__}: {e}")
    print(f"\n{len(urls) - len(failed)}/{len(urls)} saved to {DOCS}")
    if failed:
        print("Failed (save these by hand, e.g. browser 'Save as PDF' into data/docs/):")
        print("\n".join(f"  {u}" for u in failed))


if __name__ == "__main__":
    import urllib.parse  # noqa: E402 (used in fetch_article)
    main(sys.argv[1])

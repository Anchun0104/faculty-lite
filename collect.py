"""Collect public HTML evidence for an AI assistant. Python 3.10+, standard library."""
import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.request import Request, urlopen


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.blocks, self.links, self.skip = [], [], []
        self.href, self.label = None, []

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "template", "noscript"):
            self.skip.append(tag)
        if self.skip:
            return
        if tag == "a":
            self.href, self.label = dict(attrs).get("href"), []
        if tag in ("article", "section", "div", "li", "p", "tr", "h1", "h2", "h3", "h4", "dt", "dd"):
            self.blocks.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.blocks.append(data)
            if self.href:
                self.label.append(data)

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
        elif tag == "a" and self.href:
            self.links.append((self.href, " ".join(" ".join(self.label).split())))
            self.href = None


def extract(body, base, pattern):
    page = Page()
    page.feed(body)
    page.close()
    links, mail = {}, []
    for href, label in page.links:
        if href.lower().startswith("mailto:"):
            mail.append(href[7:].split("?")[0])
            continue
        try:
            url = urldefrag(urljoin(base, href))[0]
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None:
            continue
        if not pattern.search(parts.path):
            continue
        names = links.setdefault(url, [])
        if label and label not in names:
            names.append(label)
    text = [" ".join(line.split()) for line in " ".join(page.blocks).splitlines() if line.strip()]
    return dict(links=links, text=text, mailto=list(dict.fromkeys(mail)))


def collect(url, args, meta):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("expected a public HTTP(S) URL without credentials")
    key = hashlib.sha256(url.encode()).hexdigest()
    data = args.out / (key + ".json")
    path = args.out / (key + ".html")
    if data.exists() or (not args.html and path.exists()):
        raise FileExistsError("snapshot exists, reuse it or choose a new output directory")
    if args.html:
        raw = args.html.read_bytes()
        meta["input"] = str(args.html)
        encoding = args.encoding
    else:
        req = Request(url, headers={"User-Agent": "Faculty-Lite/1.0 (public academic directories)"})
        with urlopen(req, timeout=25) as res:
            meta.update(final_url=res.url, status=res.status, fetched_at=datetime.now(timezone.utc).isoformat())
            if res.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
                raise ValueError("not HTML, check original content type")
            encoding = res.headers.get_content_charset() or args.encoding
            raw = res.read(16_000_001)
            if len(raw) > 16_000_000:
                raise ValueError("HTML exceeds 16 MB")
    meta["sha256"] = hashlib.sha256(raw).hexdigest()
    result = extract(raw.decode(encoding), meta["final_url"], args.match)
    if not args.html:
        with path.open("xb") as f:
            f.write(raw)
        meta["input"] = path.name
    with data.open("x", encoding="utf-8") as f:
        json.dump({**meta, **result}, f, ensure_ascii=False)
    return dict(file=data.name, status=meta["status"], links=len(result["links"]), blocks=len(result["text"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("url", nargs="?")
    source.add_argument("--list", type=Path, help="UTF-8 file of reviewed public URLs, one per line")
    parser.add_argument("--out", required=True, type=Path, help="new snapshot directory")
    parser.add_argument("--html", type=Path, help="use a saved snapshot instead of requesting the URL")
    parser.add_argument("--match", type=re.compile, default=re.compile(""), help="filter link paths only")
    parser.add_argument("--encoding", default="utf-8-sig")
    args = parser.parse_args()
    if args.list and args.html:
        parser.error("--html requires one URL")
    lines = args.list.read_text(encoding="utf-8-sig").splitlines() if args.list else [args.url]
    urls = list(dict.fromkeys(urldefrag(v.strip())[0] for v in lines if v.strip()))
    if not urls:
        parser.error("empty input")
    args.out.mkdir(parents=True, exist_ok=True)
    failed = 0
    for i, url in enumerate(urls):
        if i:
            time.sleep(1)
        meta = dict(url=url, final_url=url, fetched_at=None, status=None)
        try:
            result = collect(url, args, meta)
        except (OSError, ValueError, LookupError, HTTPException) as exc:
            result = dict(status=exc.code if isinstance(exc, HTTPError) else meta["status"], error=str(exc))
            if isinstance(exc, HTTPError):
                result["fetched_at"] = datetime.now(timezone.utc).isoformat()
            failed += 1
        with (args.out / "index.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps({**meta, **result}, ensure_ascii=False) + "\n")
        if result["status"] in (403, 429):
            break
    print(json.dumps(dict(total=len(urls), saved=i+1-failed, failed=failed, unattempted=len(urls)-i-1)))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())

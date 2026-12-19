import argparse
import html
from html.parser import HTMLParser
from pathlib import Path

import requests

from scripts.content_model import load_json, save_json, source_hash, utc_now


ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "_pipeline" / "wordpress_sources.json"
API = "https://public-api.wordpress.com/wp/v2/sites/largelearningmodel.wordpress.com/posts"


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0

    def handle_starttag(self, tag, _attrs):
        if tag in {"script", "style", "iframe", "object", "embed", "svg"}:
            self.skip += 1
        elif tag in {"p", "br", "li", "h1", "h2", "h3", "h4", "blockquote", "pre"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "iframe", "object", "embed", "svg"} and self.skip:
            self.skip -= 1
        elif tag in {"p", "li", "h1", "h2", "h3", "h4", "blockquote", "pre"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def clean_html(value):
    parser = TextExtractor()
    parser.feed(value or "")
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    return "\n".join(line for line in lines if line)


def fetch_posts(refresh=False, session=requests, per_page=50):
    existing_doc = load_json(CACHE, None)
    if existing_doc and not refresh and existing_doc.get("items"):
        return existing_doc
    response = session.get(
        API,
        params={"per_page": per_page, "_fields": "id,date,date_gmt,modified,modified_gmt,slug,link,title,content"},
        timeout=30,
    )
    response.raise_for_status()
    posts = response.json()
    if not isinstance(posts, list) or not posts:
        raise ValueError("expected a non-empty list of WordPress posts")
    items = dict((existing_doc or {}).get("items", {}))
    added = 0
    for post in posts:
        stable_id = str(post["id"])
        if stable_id in items:
            continue
        source_text = clean_html(post["content"]["rendered"])
        if len(source_text.split()) < 8:
            continue
        items[stable_id] = {
            "wordpress_id": int(post["id"]),
            "original_title": html.unescape(clean_html(post["title"]["rendered"])),
            "published_at": post["date"],
            "published_at_gmt": post.get("date_gmt", ""),
            "original_modified_at": post["modified"],
            "original_modified_at_gmt": post.get("modified_gmt", ""),
            "source_url": post["link"],
            "source_text": source_text,
            "source_hash": source_hash(source_text),
        }
        added += 1
    if added > 0 or not CACHE.exists():
        cache = {
            "schema_version": 1,
            "retrieved_at": utc_now(),
            "items": items,
        }
        save_json(CACHE, cache)
    else:
        cache = {
            "schema_version": 1,
            "retrieved_at": (existing_doc or {}).get("retrieved_at", ""),
            "items": items,
        }
    return cache


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", dest="refresh", action="store_true", default=True)
    parser.add_argument("--no-refresh", dest="refresh", action="store_false")
    args = parser.parse_args()
    fetch_posts(refresh=args.refresh)

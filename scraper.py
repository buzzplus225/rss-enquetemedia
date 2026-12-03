#!/usr/bin/env python3
"""
Scraper Enquête Media -> flux RSS.

Source   : sitemap.xml (liste complète des articles publics)
Détails  : JSON Inertia embarqué dans chaque page article (data-page)
Cache    : cache.json (slug -> données) pour ne refetcher que le delta
Robots   : robots.txt respecté (double ceinture avec les filtres locaux)
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from xml.sax.saxutils import escape

import requests
import yaml
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "config.yaml"))


def load_config() -> dict:
    with CONFIG_FILE.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


CFG = load_config()
SITE = CFG["site"]
SCR = CFG["scraper"]
FIL = CFG["filters"]
FEED_CFG = CFG["feed"]

BASE_URL = SITE["base_url"]
SITEMAP_URL = BASE_URL + SITE["sitemap_path"]
ROBOTS_URL = BASE_URL + SITE["robots_path"]
FEED_FILE = Path(SCR["feed_file"])
CACHE_FILE = Path(SCR["cache_file"])
MAX_ITEMS = SCR["max_items"]

HEADERS = {
    "User-Agent": SCR["user_agent"],
    "Accept-Language": "fr-FR,fr;q=0.9",
}

session = requests.Session()
session.headers.update(HEADERS)

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def fetch(url: str) -> str:
    r = session.get(url, timeout=SCR["request_timeout"])
    r.raise_for_status()
    return r.text


# ---------------------------------------------------------------------------
# Filtrage des URL
# ---------------------------------------------------------------------------


def is_article(url: str) -> bool:
    """Filtre basé sur robots.txt + pages de section connues."""
    path = urlparse(url).path.strip("/")
    if not path:
        return False

    # Routes interdites par robots.txt
    for prefix in FIL["forbidden_prefixes"]:
        if path == prefix.rstrip("/") or path.startswith(prefix):
            return False

    # Pages de section / statiques
    if path in set(FIL["excluded_paths"]):
        return False

    # Heuristique : un slug d'article contient au moins N tirets
    return path.count("-") >= FIL["min_hyphens_in_slug"]


# ---------------------------------------------------------------------------
# Sitemap
# ---------------------------------------------------------------------------


def parse_sitemap(xml_text: str) -> list[dict]:
    soup = BeautifulSoup(xml_text, "xml")
    entries = []
    for loc in soup.find_all("loc"):
        url = loc.get_text(strip=True)
        parent = loc.find_parent("url")
        lastmod = ""
        if parent and parent.find("lastmod"):
            lastmod = parent.find("lastmod").get_text(strip=True)
        if is_article(url):
            entries.append({"url": url, "lastmod": lastmod})
    return entries


def slug_from_url(url: str) -> str:
    return urlparse(url).path.strip("/").split("/")[-1]


# ---------------------------------------------------------------------------
# Robots.txt
# ---------------------------------------------------------------------------


def fetch_robots() -> str:
    try:
        return fetch(ROBOTS_URL)
    except Exception:
        return ""


def check_robots(path: str, robots_txt: str) -> bool:
    """Retourne True si `path` est autorisé pour User-Agent: *."""
    in_star = False
    for line in robots_txt.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "user-agent":
            in_star = v == "*"
        elif k == "disallow" and in_star and v and path.startswith(v):
            return False
    return True


# ---------------------------------------------------------------------------
# Extraction article
# ---------------------------------------------------------------------------


def extract_inertia(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    tag = soup.find("script", {"data-page": "app"})
    if not tag:
        return {}
    try:
        return json.loads(tag.string)
    except Exception:
        return {}


def parse_article(url: str) -> dict | None:
    try:
        html = fetch(url)
    except Exception as e:
        print(f"  [err] {url}: {e}", file=sys.stderr)
        return None

    page = extract_inertia(html)
    props = page.get("props", {}) or {}

    article = (
        props.get("article")
        or props.get("post")
        or (props.get("data") or {}).get("article")
        or {}
    )
    if not article and "title" in props:
        article = props

    # Fallback HTML brut si Inertia ne contient pas l'article (premium, etc.)
    if not article or not article.get("title"):
        soup = BeautifulSoup(html, "html.parser")
        h1 = soup.find("h1")
        if not h1:
            return None
        meta_desc = soup.find("meta", {"name": "description"})
        article = {
            "title": h1.get_text(strip=True),
            "excerpt": meta_desc.get("content", "") if meta_desc else "",
            "content": "",
        }

    journalist = article.get("journalist") or {}
    author = (
        (journalist.get("user") or {}).get("name")
        or journalist.get("bio", "")
    )

    return {
        "title": (article.get("title") or "").strip(),
        "excerpt": article.get("excerpt") or article.get("description", ""),
        "content_html": article.get("content") or article.get("body") or "",
        "image": article.get("featured_image") or article.get("image", ""),
        "author": author,
        "published_at": article.get("published_at") or article.get("created_at", ""),
        "category": (article.get("category") or {}).get("name", ""),
        "type": article.get("type", ""),
        "access": article.get("access", ""),
    }


# ---------------------------------------------------------------------------
# Construction RSS
# ---------------------------------------------------------------------------


def to_rfc822(iso: str) -> str:
    if not iso:
        return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    except Exception:
        return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def build_item(slug: str, data: dict, url: str) -> str:
    title = escape(data.get("title", ""))

    excerpt = data.get("excerpt", "") or ""
    max_len = FEED_CFG["max_description_chars"]
    if len(excerpt) > max_len:
        excerpt = excerpt[:max_len].rsplit(" ", 1)[0] + "…"
    excerpt = escape(excerpt)

    author = escape(data.get("author", "") or "")
    pub = to_rfc822(data.get("published_at", ""))

    if FEED_CFG["include_full_content"]:
        content = data.get("content_html") or excerpt
    else:
        content = excerpt

    image = data.get("image", "")
    if image and "<img" not in content:
        content = f'<p><img src="{escape(image)}" alt="{title}"/></p>' + content

    cats = [escape(data[k]) for k in ("category", "type") if data.get(k)]
    cat_xml = "".join(f"<category>{c}</category>" for c in cats)

    return f"""    <item>
      <title>{title}</title>
      <link>{escape(url)}</link>
      <guid isPermaLink="true">{escape(url)}</guid>
      <description>{excerpt}</description>
      <content:encoded><![CDATA[{content}]]></content:encoded>
      <dc:creator>{author}</dc:creator>
      {cat_xml}
      <pubDate>{pub}</pubDate>
    </item>"""


def build_feed(articles: list[tuple[str, dict, str]]) -> str:
    items = "\n".join(build_item(slug, data, url) for slug, data, url in articles)
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:content="http://purl.org/rss/1.0/modules/content/"
     xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{escape(SITE['feed_title'])}</title>
    <link>{BASE_URL}/</link>
    <atom:link href="{BASE_URL}/feed.xml" rel="self" type="application/rss+xml"/>
    <description>{escape(SITE['feed_description'])}</description>
    <language>{SITE['feed_language']}</language>
    <lastBuildDate>{now}</lastBuildDate>
{items}
  </channel>
</rss>
"""


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_cache(cache: dict) -> None:
    CACHE_FILE.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    print(f"→ Fetch sitemap {SITEMAP_URL}")
    try:
        sitemap_xml = fetch(SITEMAP_URL)
    except Exception as e:
        print(f"✘ Impossible de récupérer le sitemap : {e}", file=sys.stderr)
        return 1

    entries = parse_sitemap(sitemap_xml)
    print(f"  {len(entries)} articles candidats")

    if SCR["respect_robots"]:
        robots = fetch_robots()
        if robots:
            before = len(entries)
            entries = [
                e for e in entries
                if check_robots(urlparse(e["url"]).path, robots)
            ]
            print(f"  robots.txt : {before - len(entries)} exclus")

    # Trie par lastmod décroissant pour prioriser les plus récents
    entries.sort(key=lambda e: e.get("lastmod") or "", reverse=True)
    entries = entries[: MAX_ITEMS * 2]  # marge avant filtrage final

    cache = load_cache()
    results: list[tuple[str, dict, str]] = []

    for i, entry in enumerate(entries, 1):
        slug = slug_from_url(entry["url"])
        cached = cache.get(slug)

        if cached and cached.get("_lastmod") == entry["lastmod"]:
            data = cached
            print(f"  [{i}/{len(entries)}] cache · {slug[:60]}")
        else:
            print(f"  [{i}/{len(entries)}] fetch · {slug[:60]}")
            data = parse_article(entry["url"])
            if not data:
                continue
            data["_lastmod"] = entry["lastmod"]
            cache[slug] = data
            time.sleep(SCR["delay_between_requests"])

        results.append((slug, data, entry["url"]))
        if len(results) >= MAX_ITEMS:
            break

    # Tri final par date de publication
    results.sort(key=lambda r: r[1].get("published_at", ""), reverse=True)

    FEED_FILE.write_text(build_feed(results), encoding="utf-8")
    save_cache(cache)
    print(f"✔ {FEED_FILE} : {len(results)} items")
    return 0


if __name__ == "__main__":
    sys.exit(main())

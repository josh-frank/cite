#!/usr/bin/env python3
"""
cite.py — Generate a Wikipedia {{cite web}} / {{cite news}} template from a URL.

Usage:
    python cite.py <url> [--web | --news] [--archive] [--archive-fresh] [-o output.txt]

Examples:
    python cite.py https://www.bbc.com/news/some-article
    python cite.py https://example.com/page --web --archive
    python cite.py https://example.com/page --news --archive-fresh -o cite.txt
"""

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

USER_AGENT = (
    "Mozilla/5.0 (compatible; CiteBot/1.0; "
    "+https://en.wikipedia.org/wiki/Wikipedia:Citing_sources)"
)
TIMEOUT = 10


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #

def fetch_page(url):
    """Fetch the page HTML. Returns (html, status_code, final_url) or (None, None, None) on failure."""
    try:
        resp = requests.get(
            url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, allow_redirects=True
        )
        return resp.text, resp.status_code, resp.url
    except requests.RequestException as e:
        print(f"warning: could not fetch page ({e})", file=sys.stderr)
        return None, None, None


# --------------------------------------------------------------------------- #
# Metadata extraction
# --------------------------------------------------------------------------- #

def extract_json_ld(soup):
    """Return the first JSON-LD block that looks like an Article/NewsArticle, else {}."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue

        candidates = data if isinstance(data, list) else [data]
        # @graph is a common wrapper pattern
        for c in list(candidates):
            if isinstance(c, dict) and "@graph" in c:
                candidates.extend(c["@graph"])

        for item in candidates:
            if not isinstance(item, dict):
                continue
            types = item.get("@type", "")
            types = types if isinstance(types, list) else [types]
            if any(t in ("NewsArticle", "Article", "BlogPosting", "Report") for t in types):
                return item
    return {}


def get_meta(soup, **attrs):
    tag = soup.find("meta", attrs=attrs)
    return tag.get("content", "").strip() if tag and tag.get("content") else None


def get_all_meta(soup, **attrs):
    tags = soup.find_all("meta", attrs=attrs)
    return [t.get("content", "").strip() for t in tags if t.get("content", "").strip()]


def split_author_string(raw):
    """Split a comma/'and'/'&'-joined author string into individual names.
    Fragile by nature (e.g. 'Jane Smith, Jr.' would misparse) but handles
    the common 'Jane Smith, John Doe' and 'Jane Smith and John Doe' cases."""
    raw = re.sub(r"\s*&\s*", ", ", raw)
    raw = re.sub(r"\s+and\s+", ", ", raw, flags=re.IGNORECASE)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts


def extract_authors(json_ld, soup):
    """Return a list of author name strings (possibly empty)."""
    author = json_ld.get("author")
    if isinstance(author, dict):
        author = [author]

    if isinstance(author, list) and author:
        names = []
        for a in author:
            if isinstance(a, dict) and a.get("name"):
                names.append(a["name"].strip())
            elif isinstance(a, str) and a.strip():
                names.append(a.strip())
        if names:
            return names

    if isinstance(author, str) and author.strip():
        return split_author_string(author.strip())

    # Fallback: some sites repeat <meta name="author"> once per author
    meta_authors = get_all_meta(soup, name="author")
    if len(meta_authors) > 1:
        return meta_authors
    if len(meta_authors) == 1:
        return split_author_string(meta_authors[0])

    meta_article_author = get_meta(soup, property="article:author")
    if meta_article_author:
        return split_author_string(meta_article_author)

    return []


def extract_publisher(json_ld):
    pub = json_ld.get("publisher")
    if isinstance(pub, dict) and pub.get("name"):
        return pub["name"]
    if isinstance(pub, str):
        return pub.strip()
    return None


def extract_date(json_ld, soup):
    date_str = (
        json_ld.get("datePublished")
        or json_ld.get("dateCreated")
        or get_meta(soup, property="article:published_time")
        or get_meta(soup, name="date")
        or get_meta(soup, name="publish-date")
    )
    if not date_str:
        return None
    # normalize to YYYY-MM-DD
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            dt = datetime.strptime(date_str[: len(fmt) + 6], fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    # last resort: pull the first YYYY-MM-DD-shaped substring
    match = re.search(r"\d{4}-\d{2}-\d{2}", date_str)
    return match.group(0) if match else None


def extract_title(json_ld, soup):
    title = json_ld.get("headline") or get_meta(soup, property="og:title")
    if not title and soup.title and soup.title.string:
        title = soup.title.string.strip()
        # strip common " - Site Name" / " | Site Name" suffixes
        title = re.split(r"\s*[\|\-–]\s*[^\|\-–]{2,40}$", title)[0].strip()
    return title


def extract_site_name(json_ld, soup, url):
    site = get_meta(soup, property="og:site_name") or extract_publisher(json_ld)
    if site:
        return site
    domain = urlparse(url).netloc.replace("www.", "")
    return domain


def looks_like_news(json_ld, soup):
    types = json_ld.get("@type", "")
    types = types if isinstance(types, list) else [types]
    if any(t in ("NewsArticle", "Report") for t in types):
        return True
    if soup.find("meta", property="og:type", content=re.compile("article")):
        return True
    if json_ld.get("datePublished") and extract_authors(json_ld, soup):
        return True
    return False


def extract_metadata(html, url):
    soup = BeautifulSoup(html, "html.parser")
    json_ld = extract_json_ld(soup)

    canonical_tag = soup.find("link", rel="canonical")
    canonical_url = canonical_tag.get("href").strip() if canonical_tag and canonical_tag.get("href") else url

    return {
        "title": extract_title(json_ld, soup),
        "authors": extract_authors(json_ld, soup),
        "publisher": extract_publisher(json_ld),
        "site_name": extract_site_name(json_ld, soup, url),
        "date": extract_date(json_ld, soup),
        "url": canonical_url,
        "is_news": looks_like_news(json_ld, soup),
    }


# --------------------------------------------------------------------------- #
# Wayback Machine
# --------------------------------------------------------------------------- #

def check_wayback_snapshot(url):
    """Query the Availability API. Returns dict with archive_url/timestamp or None."""
    try:
        resp = requests.get(
            "https://archive.org/wayback/available",
            params={"url": url},
            timeout=TIMEOUT,
        )
        data = resp.json()
        snap = data.get("archived_snapshots", {}).get("closest")
        if snap and snap.get("available"):
            return {"archive_url": snap["url"], "timestamp": snap["timestamp"]}
    except (requests.RequestException, ValueError) as e:
        print(f"warning: wayback availability check failed ({e})", file=sys.stderr)
    return None


def request_fresh_snapshot(url):
    """Trigger a Save Page Now capture. Returns dict with archive_url/timestamp or None."""
    try:
        resp = requests.get(
            f"https://web.archive.org/save/{url}",
            headers={"User-Agent": USER_AGENT},
            timeout=30,
        )
        content_location = resp.headers.get("Content-Location")
        if content_location:
            match = re.search(r"/web/(\d{14})/", content_location)
            if match:
                timestamp = match.group(1)
                return {
                    "archive_url": f"https://web.archive.org{content_location}",
                    "timestamp": timestamp,
                }
    except requests.RequestException as e:
        print(f"warning: save page now request failed ({e})", file=sys.stderr)
    return None


def wayback_timestamp_to_date(ts):
    try:
        return datetime.strptime(ts, "%Y%m%d%H%M%S").strftime("%Y-%m-%d")
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Template formatting
# --------------------------------------------------------------------------- #

def escape_value(value):
    if value is None:
        return ""
    return value.replace("|", "{{!}}").replace("=", "{{=}}")


def split_name(full_name):
    """Best-effort split of 'Jane Smith' into (first='Jane', last='Smith')."""
    if not full_name:
        return None, None
    parts = full_name.strip().split()
    if len(parts) == 1:
        return None, parts[0]
    return " ".join(parts[:-1]), parts[-1]


def build_citation(meta, template_type, page_status=None, archive_info=None, display_authors=None):
    fields = []
    fields.append(("url", escape_value(meta["url"])))
    if meta.get("title"):
        fields.append(("title", escape_value(meta["title"])))

    authors = meta.get("authors") or []
    shown_authors = authors[:display_authors] if display_authors else authors

    if len(shown_authors) == 1:
        # single author: use the unnumbered last=/first= form, standard convention
        first, last = split_name(shown_authors[0])
        if last:
            fields.append(("last", escape_value(last)))
            if first:
                fields.append(("first", escape_value(first)))
    elif len(shown_authors) > 1:
        for i, name in enumerate(shown_authors, start=1):
            first, last = split_name(name)
            if last:
                fields.append((f"last{i}", escape_value(last)))
                if first:
                    fields.append((f"first{i}", escape_value(first)))
        if display_authors and len(authors) > display_authors:
            fields.append(("display-authors", "etal"))

    if meta.get("date"):
        fields.append(("date", meta["date"]))

    if template_type == "cite news":
        if meta.get("site_name"):
            fields.append(("work", escape_value(meta["site_name"])))
    else:
        if meta.get("site_name"):
            fields.append(("website", escape_value(meta["site_name"])))

    if meta.get("publisher") and meta.get("publisher") != meta.get("site_name"):
        fields.append(("publisher", escape_value(meta["publisher"])))

    if archive_info:
        fields.append(("archive-url", archive_info["archive_url"]))
        archive_date = wayback_timestamp_to_date(archive_info["timestamp"])
        if archive_date:
            fields.append(("archive-date", archive_date))
        if page_status:
            fields.append(("url-status", page_status))

    fields.append(("access-date", datetime.now(timezone.utc).strftime("%Y-%m-%d")))

    body = " |".join(f"{k}={v}" for k, v in fields)
    return f"{{{{{template_type} |{body}}}}}"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    parser = argparse.ArgumentParser(
        description="Generate a Wikipedia {{cite web}}/{{cite news}} template from a URL."
    )
    parser.add_argument("url", help="URL of the page to cite")

    type_group = parser.add_mutually_exclusive_group()
    type_group.add_argument("--web", action="store_true", help="Force {{cite web}}")
    type_group.add_argument("--news", action="store_true", help="Force {{cite news}}")

    parser.add_argument(
        "--archive", action="store_true",
        help="Check web.archive.org for an existing snapshot and add archive params"
    )
    parser.add_argument(
        "--archive-fresh", action="store_true",
        help="Like --archive, but request a new Save Page Now capture if no recent snapshot exists"
    )
    parser.add_argument("-o", "--output", help="Write citation to this file instead of stdout")
    parser.add_argument(
        "--display-authors", type=int, default=None, metavar="N",
        help="List only the first N authors, then add |display-authors=etal"
    )

    args = parser.parse_args()
    do_archive = args.archive or args.archive_fresh

    html, status_code, final_url = fetch_page(args.url)
    if html is None:
        print("error: failed to fetch the page; cannot extract metadata.", file=sys.stderr)
        sys.exit(1)

    meta = extract_metadata(html, final_url or args.url)

    if not meta.get("title"):
        print("warning: could not determine a title; you'll need to fill it in manually.", file=sys.stderr)

    if args.web:
        template_type = "cite web"
    elif args.news:
        template_type = "cite news"
    else:
        template_type = "cite news" if meta["is_news"] else "cite web"

    archive_info = None
    page_status = None
    if do_archive:
        page_status = "live" if status_code and status_code < 400 else "dead"
        archive_info = check_wayback_snapshot(final_url or args.url)
        if not archive_info and args.archive_fresh:
            archive_info = request_fresh_snapshot(final_url or args.url)
        if not archive_info:
            print("warning: no archive snapshot found/created; omitting archive params.", file=sys.stderr)

    citation = build_citation(meta, template_type, page_status, archive_info, args.display_authors)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(citation + "\n")
        print(f"Citation written to {args.output}")
    else:
        print(citation)


if __name__ == "__main__":
    main()
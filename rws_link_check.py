#!/usr/bin/env python3
"""
RWS link checker.

Validates every source link in a generated story (conservative / liberal /
factcheck sections). Dead links (404/410/DNS failure) and stale links (URL
dated two or more years before the story) are removed: inline <a> tags are
unwrapped to plain text and dead entries are dropped from "sources".

Links that merely block bots (401/403/429/5xx/timeouts) are kept, because we
cannot tell whether they are good.

Usage as a module:
    from rws_link_check import clean_story_links
    content, report = clean_story_links(content)

Usage as a script (repairs a story JSON in place, prints a report):
    python3 rws_link_check.py 2026-11-24-some-story.json
"""
import datetime
import json
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SECTIONS = ("conservative", "liberal", "factcheck")
UA = "Mozilla/5.0 (compatible; RWS-LinkCheck/1.0; +https://redwhiteandskewed.com)"
URL_RE = re.compile(r'https?://[^\s"\'<>)\\]+')
ANCHOR_RE = re.compile(r'<a\b[^>]*?href=\\?"([^"\\]+)\\?"[^>]*>(.*?)</a>', re.S | re.I)


def _stale(url, story_year):
    """True if the URL carries a year two or more years older than the story."""
    for y in re.findall(r'(?<!\d)(20\d\d)(?!\d)', url):
        if int(y) <= story_year - 2:
            return True
    return False


def check_url(url, story_year, timeout=15):
    """Return (status, reason) where status is 'ok', 'dead' or 'unknown'."""
    if _stale(url, story_year):
        return "dead", "stale (URL dated 2+ years before the story)"
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                final = r.geturl()
                if _stale(final, story_year):
                    return "dead", f"redirects to stale URL {final[:80]}"
                return "ok", str(r.status)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return "dead", f"HTTP {e.code}"
            if method == "HEAD" and e.code in (400, 403, 405, 501):
                continue  # retry with GET
            return "unknown", f"HTTP {e.code}"
        except urllib.error.URLError as e:
            return "dead", f"unreachable ({e.reason})"
        except Exception as e:  # timeouts, SSL quirks, etc.
            return "unknown", type(e).__name__
    return "unknown", "no result"


def _collect_urls(content):
    urls = set()
    for sec in SECTIONS:
        block = content.get(sec) or {}
        for p in block.get("paragraphs", []):
            urls.update(URL_RE.findall(p))
        for s in block.get("sources", []):
            if s.get("url"):
                urls.add(s["url"])
    return urls


def clean_story_links(content, story_year=None):
    """Return (cleaned_content, report). Mutates and returns `content`."""
    story_year = story_year or datetime.date.today().year
    urls = _collect_urls(content)
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = dict(zip(urls, ex.map(lambda u: check_url(u, story_year), urls)))

    dead = {u: r[1] for u, r in results.items() if r[0] == "dead"}
    unknown = {u: r[1] for u, r in results.items() if r[0] == "unknown"}

    def unwrap(match):
        return match.group(2) if match.group(1) in dead else match.group(0)

    for sec in SECTIONS:
        block = content.get(sec)
        if not block:
            continue
        if "paragraphs" in block:
            block["paragraphs"] = [ANCHOR_RE.sub(unwrap, p) for p in block["paragraphs"]]
        if "sources" in block:
            block["sources"] = [s for s in block["sources"] if s.get("url") not in dead]

    report = {
        "checked": len(urls),
        "ok": len(urls) - len(dead) - len(unknown),
        "dead": dead,
        "unknown": unknown,
    }
    return content, report


def format_report(report):
    lines = [f"Checked {report['checked']} links: {report['ok']} ok, "
             f"{len(report['dead'])} removed, {len(report['unknown'])} unverifiable."]
    for u, why in report["dead"].items():
        lines.append(f"  REMOVED {why}: {u}")
    for u, why in report["unknown"].items():
        lines.append(f"  KEPT (could not verify, {why}): {u}")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = sys.argv[1]
    with open(path) as f:
        story = json.load(f)
    year = int(str(story.get("date", ""))[:4] or datetime.date.today().year)
    story, rep = clean_story_links(story, year)
    print(format_report(rep))
    if rep["dead"]:
        with open(path, "w") as f:
            json.dump(story, f, indent=2)
        print(f"Updated {path}")

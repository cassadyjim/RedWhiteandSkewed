#!/usr/bin/env python3
"""
RWS post-publish verifier.

Confirms a published story is actually live and complete:
  * local story JSON has real body text in both columns, a fact-check and an image
  * https://www.redwhiteandskewed.com/stories/<slug>.html returns 200 with the title and real body paragraphs
  * the live story JSON, stories/index.json and stories/latest.json were updated
  * sitemap.xml lists the story
  * the hero image URL resolves
  * (when Wix credentials exist) the Wix CMS item exists

Usage as a module:
    from rws_verify_publish import verify_story
    report = verify_story("2026-12-06-some-story.json")
    report["ok"], report["checks"]

Usage as a script:
    python3 rws_verify_publish.py 2026-12-06-some-story.json
"""
import html
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

SCRIPT_DIR = pathlib.Path(__file__).parent
BASE = "https://www.redwhiteandskewed.com"
UA = "Mozilla/5.0 (compatible; RWS-Verify/1.0; +https://redwhiteandskewed.com)"
MIN_PARAGRAPHS = 3          # per column (conservative / liberal)
MIN_PAGE_PARAGRAPHS = 8     # <p> tags on the rendered story page


def _get(url, timeout=20):
    """Return (status, body_text). status 0 on network failure."""
    req = urllib.request.Request(url + ("&" if "?" in url else "?") + f"_v={int(time.time())}",
                                 headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def _head_ok(url, timeout=15):
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status < 400
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (403, 405):
                continue
            return False
        except Exception:
            return False
    return False


def check_local(story):
    """Checks that need no network. Returns list of (name, ok, detail)."""
    checks = []
    for col in ("conservative", "liberal"):
        paras = (story.get(col) or {}).get("paragraphs") or []
        words = sum(len(re.sub(r"<[^>]+>", "", str(p)).split()) for p in paras)
        checks.append((f"{col} body", len(paras) >= MIN_PARAGRAPHS and words >= 120,
                       f"{len(paras)} paragraphs, {words} words"))
    fc = story.get("factcheck") or {}
    checks.append(("fact-check present", bool(fc.get("paragraphs") or fc.get("sources") or fc.get("verdict")),
                   ", ".join(fc.keys()) or "empty"))
    img = (story.get("image") or {}).get("url", "")
    checks.append(("image url set", bool(img), img[:70] or "none"))
    checks.append(("poll present", bool(story.get("poll")), ""))
    return checks


def verify_story(story_filename, attempts=4, wait=20, check_wix=True):
    """Verify a published story. Retries the network checks to allow upload propagation."""
    story_path = SCRIPT_DIR / story_filename
    report = {"story": story_filename, "ok": False, "checks": [], "warnings": []}
    try:
        story = json.loads(story_path.read_text())
    except Exception as e:
        report["checks"].append(("local story JSON readable", False, str(e)))
        return report

    slug = story_path.stem
    title = story.get("title", "")
    report["checks"].extend(check_local(story))

    net = []
    for attempt in range(1, attempts + 1):
        net = []
        status, page = _get(f"{BASE}/stories/{slug}.html")
        page_text = html.unescape(page)
        n_p = len(re.findall(r"<p[\s>]", page))
        title_probe = re.sub(r"\s+", " ", title)[:40]
        net.append(("story page 200", status == 200, f"HTTP {status}"))
        net.append(("story page has title", bool(title_probe) and title_probe in re.sub(r"\s+", " ", page_text),
                    title_probe))
        net.append(("story page has body", n_p >= MIN_PAGE_PARAGRAPHS, f"{n_p} <p> tags"))

        status, _ = _get(f"{BASE}/stories/{story_filename}")
        net.append(("live story JSON 200", status == 200, f"HTTP {status}"))

        status, idx = _get(f"{BASE}/stories/index.json")
        net.append(("listed in index.json", status == 200 and story_filename in idx, f"HTTP {status}"))

        status, latest = _get(f"{BASE}/stories/latest.json")
        latest_title = ""
        try:
            latest_title = json.loads(latest).get("title", "")
        except Exception:
            pass
        net.append(("latest.json is this story", status == 200 and latest_title == title,
                    latest_title[:50] or f"HTTP {status}"))

        status, sm = _get(f"{BASE}/sitemap.xml")
        net.append(("in sitemap.xml", status == 200 and f"/stories/{slug}.html" in sm, f"HTTP {status}"))

        img = (story.get("image") or {}).get("url", "")
        net.append(("hero image resolves", bool(img) and _head_ok(img), img[:60]))

        if all(ok for _, ok, _ in net):
            break
        if attempt < attempts:
            time.sleep(wait)
    report["checks"].extend(net)

    if check_wix and os.environ.get("WIX_API_KEY") and os.environ.get("WIX_SITE_ID"):
        try:
            sys.path.insert(0, str(SCRIPT_DIR))
            import rws_to_wix
            item = rws_to_wix.find_item_by_slug(rws_to_wix.slugify(title)) or rws_to_wix.find_item_by_slug(slug)
            if not item:
                report["warnings"].append("Wix CMS item not found by slug lookup (informational)")
        except Exception as e:
            report["warnings"].append(f"Wix lookup error (informational): {e}")

    report["ok"] = all(ok for _, ok, _ in report["checks"])
    return report


def format_report(report):
    lines = [f"Verification for {report['story']}: {'PASS' if report['ok'] else 'FAIL'}"]
    for name, ok, detail in report["checks"]:
        lines.append(f"  [{'ok' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    for w in report.get("warnings", []):
        lines.append(f"  [warn] {w}")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    rep = verify_story(sys.argv[1], attempts=1, check_wix=False)
    print(format_report(rep))
    sys.exit(0 if rep["ok"] else 1)

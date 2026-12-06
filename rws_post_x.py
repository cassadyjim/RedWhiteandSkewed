#!/usr/bin/env python3
"""
Post a published Red White & Skewed story to X (Twitter).

Usage:
    python3 rws_post_x.py 2026-11-24-jobs-report-inflation-paychecks-divide.json
    python3 rws_post_x.py            # newest 2026-*.json in this folder

Post format (one post, <= 280 weighted chars):
    🔴 <right headline>
    🔵 <left headline>

    Same story, two spins. Fact-check + sources: <story url>

X builds the link card from the story page's og:image tags, so no media upload.

MODES (chosen automatically):
  1. API post - X_POST_LIVE=1 and X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN,
                X_ACCESS_TOKEN_SECRET set (OAuth 1.0a user context, app needs
                "Read and write" permission).
  2. Email    - SMTP_PASSWORD set (as in the GitHub workflow): emails Jim the post
                text plus a one-click "post to X" link. Nothing is posted by us.
  3. Dry run  - otherwise: prints the post only.

Failures never raise out of main(): this must not break story publishing.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import smtplib
import ssl
import sys
import time
import urllib.parse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests

SCRIPT_DIR = Path(__file__).parent
STATE_FILE = SCRIPT_DIR / "state" / "x_posted.json"
SITE = "https://www.redwhiteandskewed.com"
LIMIT = 280
URL_WEIGHT = 23  # X counts every link as 23 chars


def log(msg):
    print(f"[x] {msg}", flush=True)


def story_url(path):
    return f"{SITE}/stories/{path.stem}.html"


def weighted_len(text, url):
    n = len(text.replace(url, "x" * URL_WEIGHT))
    return n + text.count("🔴") + text.count("🔵")  # emoji weigh 2


def build_text(story, path):
    url = story_url(path)
    right = story["conservative"]["headline"].strip()
    left = story["liberal"]["headline"].strip()
    tail = f"\n\nSame story, two spins. Fact-check + sources: {url}"

    def compose(r, l):
        return f"🔴 {r}\n🔵 {l}{tail}"

    text = compose(right, left)
    while weighted_len(text, url) > LIMIT:
        # trim the longer headline one word at a time
        if len(right) >= len(left):
            right = right.rsplit(" ", 1)[0] if " " in right else right[:-1]
        else:
            left = left.rsplit(" ", 1)[0] if " " in left else left[:-1]
        shown_r = right if right == story["conservative"]["headline"].strip() else right.rstrip(",:;—-") + "…"
        shown_l = left if left == story["liberal"]["headline"].strip() else left.rstrip(",:;—-") + "…"
        text = compose(shown_r, shown_l)
    return text, url


def load_posted():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_posted(d):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(d, indent=2))


def _pct(s):
    return urllib.parse.quote(str(s), safe="~")


def oauth1_header(method, url, key, secret, token, token_secret):
    """OAuth 1.0a header. The JSON body is not part of the signature base string."""
    params = {
        "oauth_consumer_key": key,
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": token,
        "oauth_version": "1.0",
    }
    norm = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted(params.items()))
    base = "&".join([method.upper(), _pct(url), _pct(norm)])
    signing_key = f"{_pct(secret)}&{_pct(token_secret)}"
    sig = base64.b64encode(hmac.new(signing_key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    params["oauth_signature"] = sig
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(params.items()))


def post_to_x(text):
    url = "https://api.twitter.com/2/tweets"
    auth = oauth1_header(
        "POST", url,
        os.environ["X_API_KEY"], os.environ["X_API_SECRET"],
        os.environ["X_ACCESS_TOKEN"], os.environ["X_ACCESS_TOKEN_SECRET"],
    )
    r = requests.post(url, json={"text": text},
                      headers={"Authorization": auth, "Content-Type": "application/json"},
                      timeout=30)
    if r.status_code >= 300:
        raise RuntimeError(f"{r.status_code} {r.text[:300]}")
    tid = r.json()["data"]["id"]
    return f"https://x.com/i/web/status/{tid}"


def send_email(path, text, url):
    pw = os.environ["SMTP_PASSWORD"]
    frm = os.environ.get("SMTP_FROM", "info@redwhiteandskewed.com")
    to = os.environ.get("X_EMAIL_TO", "jim@redwhiteandskewed.com")
    intent = "https://x.com/intent/post?text=" + urllib.parse.quote(text)
    html_body = f"""<html><body style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto;padding:16px">
<h2>X post ready: {html.escape(path.stem)}</h2>
<p><a href="{intent}" style="display:inline-block;background:#000;color:#fff;padding:12px 20px;border-radius:24px;text-decoration:none;font-weight:bold">Post to X (text prefilled)</a></p>
<p>Click, review, and press Post. Or copy the text below:</p>
<pre style="white-space:pre-wrap;background:#f4f4f4;padding:10px">{html.escape(text)}</pre>
<p style="color:#666;font-size:12px">The link card (image + headline) is generated by X from the story page.</p>
</body></html>"""
    plain = f"One-click post: {intent}\n\nOr copy:\n\n{text}\n"
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"X post ready: {text.splitlines()[0][:70]}"
    msg["From"], msg["To"] = frm, to
    msg.attach(MIMEText(plain, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("send.one.com", 465, context=ssl.create_default_context()) as srv:
        srv.login(frm, pw)
        srv.sendmail(frm, [to], msg.as_string())


def main():
    if len(sys.argv) > 1:
        path = Path(sys.argv[1])
        if not path.is_absolute():
            path = SCRIPT_DIR / path
    else:
        files = sorted(SCRIPT_DIR.glob("2026-*.json"))
        if not files:
            log("No story files found")
            return 0
        path = files[-1]
    story = json.loads(path.read_text())
    text, url = build_text(story, path)
    live = os.environ.get("X_POST_LIVE") == "1"
    creds = all(os.environ.get(k) for k in ("X_API_KEY", "X_API_SECRET",
                                            "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET"))
    posted = load_posted()

    if live and creds:
        if path.stem in posted and "post" in posted[path.stem]:
            log(f"Already posted {path.stem}, skipping")
            return 0
        try:
            posted.setdefault(path.stem, {})["post"] = post_to_x(text)
            save_posted(posted)
            log(f"Posted {posted[path.stem]['post']}")
        except Exception as e:
            log(f"Post FAILED: {e}")
        return 0

    if os.environ.get("SMTP_PASSWORD"):
        if path.stem in posted and "emailed" in posted[path.stem]:
            log(f"Already emailed {path.stem}, skipping")
            return 0
        try:
            send_email(path, text, url)
            posted.setdefault(path.stem, {})["emailed"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            save_posted(posted)
            log(f"Emailed X post for {path.name}")
        except Exception as e:
            log(f"Email failed: {e}")
        return 0

    log(f"DRY RUN. Story: {path.name} (weighted length {weighted_len(text, url)}/{LIMIT})")
    print("-" * 60 + f"\n{text}\n" + "-" * 60)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"Unexpected error (non-fatal): {e}")
        sys.exit(0)

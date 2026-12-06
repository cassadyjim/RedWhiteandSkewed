#!/usr/bin/env python3
"""
Red White & Skewed — Daily Story Automation
Runs at 10 PM nightly via Mac cron job.

Usage:
    python3 rws_daily_auto.py              # Normal daily run
    python3 rws_daily_auto.py --test-email # Send test email only
    python3 rws_daily_auto.py --force      # Run even if already ran today
"""

import os
import json
import smtplib
import ssl
import datetime
import pathlib
import re
import subprocess
import sys
import argparse
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.request import urlopen, Request
from urllib.error import URLError
import time

SCRIPT_DIR = pathlib.Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))
import rws_selector as sel  # noqa: E402
HISTORY_FILE = SCRIPT_DIR / "story_history.json"
LOG_FILE = pathlib.Path("/tmp/rws_daily_auto.log")
LOCK_FILE = pathlib.Path("/tmp/rws_daily.lock")
STATE_FILE = SCRIPT_DIR / "state" / "pending_story.json"

# In GitHub Actions, lock file is always fresh (ephemeral /tmp), so no issue
GITHUB_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"

ENV = {}


def log_message(message):
    """Write message to log file with timestamp."""
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_entry = f"[{timestamp}] {message}\n"
    print(log_entry.rstrip())
    try:
        with open(LOG_FILE, "a") as f:
            f.write(log_entry)
    except Exception as e:
        print(f"Failed to write to log: {e}")


def load_env():
    """Load credentials from os.environ (GitHub Actions) and/or .env file."""
    global ENV

    # Load from os.environ first — used when running in GitHub Actions
    env_keys = [
        "ANTHROPIC_API_KEY", "PEXELS_API_KEY",
        "SMTP_HOST", "SMTP_PORT", "SMTP_FROM", "SMTP_PASSWORD",
        "IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD",
        "RWS_SFTP_HOST", "RWS_SFTP_USERNAME", "RWS_SFTP_PASSWORD",
        "WIX_API_KEY", "WIX_SITE_ID", "WIX_COLLECTION_ID",
        "GITHUB_TOKEN", "GITHUB_REPO",
    ]
    for key in env_keys:
        val = os.environ.get(key)
        if val:
            ENV[key] = val.strip()  # strip newlines/spaces (GitHub Secrets can have trailing newlines)

    # Then load from .env file — overrides os.environ if both present (local dev)
    env_path = SCRIPT_DIR / ".env"
    if not env_path.exists():
        if ENV:
            log_message(f"No .env file found; using {len(ENV)} env vars from environment")
        else:
            log_message("Warning: .env file not found and no env vars set")
        return

    try:
        with open(env_path, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip()
                    if value.startswith('"') and value.endswith('"'):
                        value = value[1:-1]
                    elif value.startswith("'") and value.endswith("'"):
                        value = value[1:-1]
                    ENV[key] = value
        log_message(f"Loaded {len(ENV)} env variables")
    except Exception as e:
        log_message(f"Error loading .env file: {e}")


def check_lock_file(force=False):
    """Check if script already ran today. Returns True if should proceed."""
    today = datetime.date.today().isoformat()
    
    if LOCK_FILE.exists():
        try:
            with open(LOCK_FILE, "r") as f:
                lock_date = f.read().strip()
            if lock_date == today and not force:
                log_message(f"Lock file exists with today's date. Exiting (use --force to override)")
                return False
        except Exception as e:
            log_message(f"Error reading lock file: {e}")
    
    try:
        with open(LOCK_FILE, "w") as f:
            f.write(today)
        log_message("Lock file created/updated")
    except Exception as e:
        log_message(f"Error writing lock file: {e}")
    
    return True


def load_history():
    """Story history (shared implementation lives in rws_selector)."""
    return sel.load_history()


def add_to_history(date_str, slug, topic, **kwargs):
    """Add a published story to history; entries older than 14 days are pruned."""
    sel.add_to_history(date_str, slug, topic, **kwargs)
    log_message(f"Added story to history: {slug}")


def find_pexels_image(search_terms):
    """Find a Pexels image via Claude web_search (no API key required).

    The Pexels REST API is blocked from GitHub Actions IPs. Instead, we ask
    Claude to search for a relevant landscape photo on pexels.com and return
    the direct CDN URL, photographer, and page link.
    """
    if isinstance(search_terms, list):
        search_terms = " ".join(search_terms)
    search_terms = str(search_terms).strip()

    api_key = ENV.get("ANTHROPIC_API_KEY")
    if not api_key:
        log_message("Warning: ANTHROPIC_API_KEY not set, cannot search for image")
        return {"url": "", "page": "", "credit": "Image not available"}

    try:
        import anthropic, re as _re

        client = anthropic.Anthropic(api_key=api_key)
        tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 4}]
        messages = [{
            "role": "user",
            "content": (
                f'Search pexels.com for a landscape photo about: "{search_terms}".\n\n'
                f'Run web_search with: site:pexels.com {search_terms}\n\n'
                f'From the results, find a Pexels photo page URL like:\n'
                f'  https://www.pexels.com/photo/some-title-here-1234567/\n'
                f'The number at the end (e.g. 1234567) is the photo ID. It must be greater than 500000.\n\n'
                f'Using the ACTUAL photo ID and ACTUAL photographer name you found, return ONLY this JSON:\n'
                f'{{"url":"https://images.pexels.com/photos/{{PHOTO_ID}}/pexels-photo-{{PHOTO_ID}}.jpeg?auto=compress&cs=tinysrgb&w=1200",'
                f'"page":"https://www.pexels.com/photo/{{SLUG}}-{{PHOTO_ID}}/",'
                f'"credit":"Photo: {{PHOTOGRAPHER_NAME}} / Pexels"}}\n\n'
                f'Replace {{PHOTO_ID}}, {{SLUG}}, and {{PHOTOGRAPHER_NAME}} with the REAL values from the search results.\n'
                f'No markdown fences. No explanation. Just the JSON.'
            )
        }]

        response_text = ""
        for _ in range(6):
            resp = client.messages.create(
                model="claude-haiku-5-5",
                max_tokens=2000,
                tools=tools,
                messages=messages,
            )
            if resp.stop_reason == "end_turn":
                for block in resp.content:
                    if hasattr(block, "text"):
                        response_text += block.text
                break
            elif resp.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": resp.content})
            else:
                break

        if response_text:
            # Extract JSON from response
            match = _re.search(r'\{[^{}]+\}', response_text, _re.DOTALL)
            if match:
                try:
                    result = json.loads(match.group())
                except json.JSONDecodeError:
                    result = {}
                url = result.get("url", "")
                # Reject template/placeholder URLs that Claude didn't fill in
                if (url and "pexels.com" in url
                        and "NNNNNN" not in url
                        and "/ID/" not in url
                        and "REAL_ID" not in url
                        and _re.search(r'/photos/\d+/', url)):
                    log_message(f"Image found via web search: {result.get('credit', '')} | URL: {url[:80]}")
                    return result
                elif url:
                    log_message(f"Warning: Image URL failed validation (template/invalid): {url[:80]}")

        log_message("Warning: Could not find Pexels image via web search")
        return {"url": "", "page": "", "credit": "Image not found"}

    except Exception as e:
        log_message(f"Error finding image via web search: {e}")
        return {"url": "", "page": "", "credit": "Image search failed"}


def send_story_email(stories, auto_index=None, auto_grace_min=0):
    """Send HTML email with 10 numbered story options to jim@redwhiteandskewed.com.

    The user replies with the number (1–10) of the story they want published.
    """
    today = datetime.date.today().isoformat()

    smtp_host = ENV.get("SMTP_HOST", "send.one.com")
    smtp_port = int(ENV.get("SMTP_PORT", "465"))
    from_email = ENV.get("SMTP_FROM", "info@redwhiteandskewed.com")
    to_email = "jim@redwhiteandskewed.com"

    if not ENV.get("SMTP_PASSWORD"):
        log_message("Error: SMTP_PASSWORD not set in .env")
        return False

    if auto_index is not None:
        subject = f"🗞️ RWS Story Choices — {today} — Auto-publishing #{auto_index + 1} (reply 1–{len(stories)} to override)"
    else:
        subject = f"🗞️ RWS Story Choices — {today} — Reply 1–{len(stories)} to Publish"

    # Build numbered story cards
    stories_html = ""
    for i, story in enumerate(stories, 1):
        title = story.get("title", "")
        con_head = story.get("conservative_headline", "")
        lib_head = story.get("liberal_headline", "")
        bg_color = "#ffffff" if i % 2 == 0 else "#f9f9f9"
        review = story.get("review") or {}
        pick_badge = ""
        if auto_index is not None and i - 1 == auto_index:
            bg_color = "#e8f6ec"
            pick_badge = '<span style="background:#27ae60;color:#fff;border-radius:4px;padding:2px 8px;font-size:12px;margin-left:8px;">AUTO-PICK</span>'
        scores = story.get("scores") or {}
        meta_line = " · ".join(x for x in [
            story.get("category", ""),
            f"score {scores.get('total')}/40" if scores.get("total") else "",
            f"review: {review.get('verdict')} — {review.get('reason')}" if review.get("verdict") else "",
        ] if x)
        stories_html += f"""
        <div style="background: {bg_color}; border: 1px solid #ddd; border-radius: 8px; padding: 16px; margin: 12px 0;">
            <p style="margin: 0 0 8px 0; font-size: 22px; font-weight: bold; color: #1a1a1a;">
                <span style="display: inline-block; background: #1a1a1a; color: white; border-radius: 50%; width: 32px; height: 32px; text-align: center; line-height: 32px; margin-right: 10px; font-size: 16px;">{i}</span>
                {title}{pick_badge}
            </p>
            <p style="margin: 2px 0 6px 42px; color: #777; font-size: 12px;">{meta_line}</p>
            <p style="margin: 6px 0 4px 42px; color: #c0392b; font-size: 13px;">
                🔴 <strong>Right:</strong> {con_head}
            </p>
            <p style="margin: 4px 0 0 42px; color: #2980b9; font-size: 13px;">
                🔵 <strong>Left:</strong> {lib_head}
            </p>
        </div>"""

    if auto_index is not None:
        banner_html = (f"<strong>Fully automatic:</strong> story #{auto_index + 1} will be generated, published and "
                       f"verified in about {auto_grace_min}–{auto_grace_min + 30} minutes. "
                       f"To pick a different one, <strong>reply with its number (1–{len(stories)})</strong> before then. "
                       "No reply needed otherwise.")
    else:
        banner_html = (f"<strong>Reply to this email with a number (1–{len(stories)})</strong> to publish that story today. "
                       "No reply by 9 AM tomorrow = story skipped.")

    html_body = f"""
    <html>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; background: #f4f4f4;">
        <div style="max-width: 700px; margin: 0 auto; padding: 20px;">
            <div style="text-align: center; margin-bottom: 24px; background: #1a1a1a; padding: 20px; border-radius: 10px;">
                <h1 style="color: white; margin: 0; font-size: 28px;">Red White &amp; Skewed</h1>
                <p style="color: #aaa; margin: 6px 0 0 0; font-size: 14px;">Daily Story Selection — {today}</p>
            </div>

            <div style="background: #fff3cd; border-left: 4px solid #f39c12; padding: 14px 18px; border-radius: 6px; margin-bottom: 20px;">
                <p style="margin: 0; font-size: 15px;">
                    {banner_html}
                </p>
            </div>

            {stories_html}

            <div style="text-align: center; color: #999; font-size: 11px; margin-top: 24px; border-top: 1px solid #ddd; padding-top: 14px;">
                <p>Red White &amp; Skewed Daily Automation</p>
            </div>
        </div>
    </body>
    </html>
    """

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = from_email
        msg["To"] = to_email

        msg.attach(MIMEText(html_body, "html"))

        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context) as server:
            server.login(from_email, ENV.get("SMTP_PASSWORD"))
            server.sendmail(from_email, to_email, msg.as_string())

        log_message(f"Story choice email sent to {to_email} with {len(stories)} options")
        return True

    except Exception as e:
        log_message(f"Error sending email: {e}")
        return False


def save_state(stories, auto_index=None, meta=None):
    """Save list of 10 story candidates to state/pending_story.json for reply_monitor.

    The reply_monitor reads this and uses the user's reply number (1–10) to look up
    which story was chosen, then generates and publishes only that one story.
    """
    today = datetime.date.today().isoformat()
    email_sent_at = datetime.datetime.now().isoformat()

    state = {
        "date": today,
        "email_sent_at": email_sent_at,
        "stories": stories,   # list of up to 10 story dicts
    }
    if auto_index is not None:
        state["auto_pick_index"] = auto_index        # 0-based index into stories
        state["auto_attempts"] = 0
    if meta:
        state["selector_meta"] = {k: meta.get(k) for k in ("model", "searches", "seconds", "input_tokens", "output_tokens")}

    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
        log_message(f"State saved: {len(stories)} story candidates → {STATE_FILE}")
        return True
    except Exception as e:
        log_message(f"Error saving state: {e}")
        return False


def send_alert(subject, body):
    """Plain-text alert email to Jim (best effort)."""
    try:
        from email.mime.text import MIMEText as _MT
        msg = _MT(body)
        msg["Subject"] = subject
        msg["From"] = ENV.get("SMTP_FROM", "info@redwhiteandskewed.com")
        msg["To"] = "jim@redwhiteandskewed.com"
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(ENV.get("SMTP_HOST", "send.one.com"), int(ENV.get("SMTP_PORT", "465")), context=ctx) as srv:
            srv.login(msg["From"], ENV.get("SMTP_PASSWORD", ""))
            srv.sendmail(msg["From"], msg["To"], msg.as_string())
    except Exception as e:
        log_message(f"Warning: alert email failed: {e}")


def main():
    """Main execution function."""
    parser = argparse.ArgumentParser(description="Red White & Skewed Daily Story Automation")
    parser.add_argument("--test-email", action="store_true", help="Send test email only")
    parser.add_argument("--force", action="store_true", help="Run even if already ran today")
    parser.add_argument("--dry-run", action="store_true", help="Select + review stories and print them; no email, no state, no lock")
    args = parser.parse_args()
    
    log_message("=" * 60)
    log_message("RWS Daily Story Automation Started")
    
    load_env()
    
    if args.test_email:
        log_message("Test email mode enabled")
        test_stories = [
            {
                "title": f"Test Story {i}: Policy Debate on Topic {i}",
                "slug": f"test-story-{i}",
                "topic_keywords": ["government", "policy", "test"],
                "conservative_headline": f"Conservative framing of story {i}",
                "liberal_headline": f"Liberal framing of story {i}",
                "poll_question": "Which side do you agree with?",
                "poll_option1_label": "Right",
                "poll_option1_desc": "Conservative position here",
                "poll_option2_label": "Left",
                "poll_option2_desc": "Liberal position here",
                "pexels_search_terms": "government politics news"
            }
            for i in range(1, 11)
        ]
        send_story_email(test_stories)
        log_message("Test email completed")
        return
    
    if args.dry_run:
        result = sel.select_daily(ENV.get("ANTHROPIC_API_KEY", ""), log=log_message)
        if not result:
            log_message("Dry run: selection failed")
            return
        for i, st in enumerate(result["stories"]):
            mark = "  <== AUTO-PICK" if i == result["top_index"] else ""
            rv = (st.get("review") or {})
            log_message(f"{i + 1}. [{st.get('category')}] {st.get('title')} | {rv.get('verdict')}: {rv.get('reason')}{mark}")
        log_message(f"Meta: {result['meta']}")
        return

    if not check_lock_file(force=args.force):
        log_message("Exiting: Script already ran today")
        return
    
    try:
        auto_mode = os.environ.get("RWS_AUTO_PICK", ENV.get("RWS_AUTO_PICK", "1")) != "0"
        grace = int(os.environ.get("RWS_AUTO_GRACE_MIN", "45"))

        result = sel.select_daily(ENV.get("ANTHROPIC_API_KEY", ""), log=log_message)
        if not result or not result["stories"]:
            log_message("Error: no usable stories selected, aborting")
            send_alert("RWS selector: no stories today",
                       "The selector returned no usable candidates (API error, or every candidate repeated a topic "
                       "from the last 5 days). Nothing will be published unless you run it manually.")
            return
        stories = result["stories"]
        auto_index = result["top_index"] if auto_mode else None
        if auto_mode and auto_index is None:
            send_alert("RWS selector: every candidate rejected",
                       "The standards review rejected all of today's candidates, so nothing will auto-publish. "
                       "Reply to the selection email with a number to publish one anyway.")

        # No image search here — images are fetched only when a story is chosen
        # (handle_option_1 → generate_full_story).

        email_sent = send_story_email(stories, auto_index=auto_index, auto_grace_min=grace)
        if not email_sent:
            log_message("Error: Failed to send email, aborting")
            return

        save_state(stories, auto_index=auto_index, meta=result["meta"])

        log_message(f"Success: {len(stories)} options emailed; "
                    + (f"auto-pick #{auto_index + 1} publishes after {grace} min unless overridden"
                       if auto_index is not None else "waiting for user reply"))

    except Exception as e:
        log_message(f"Unexpected error in main: {e}")
        import traceback
        log_message(traceback.format_exc())
    
    log_message("RWS Daily Story Automation Completed")
    log_message("=" * 60)


if __name__ == "__main__":
    main()

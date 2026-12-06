#!/usr/bin/env python3
"""
RWS story selector — shared by rws_daily_auto.py, rws_reply_monitor.py and
rws_selector_eval.py.

Responsibilities:
  * build the selection prompt from rws_selector_prompt.md
  * run a web-search-backed model call and parse the 10 ranked candidates
  * drop candidates that repeat a topic covered in the last DEDUP_DAYS days
  * run an independent editorial review that vetoes smear / gaffe / fake-divide items
  * pick the top surviving story for autonomous publishing

Model and search depth are configurable through environment variables so the
winner of an eval can be switched on without code changes:
  RWS_SELECTOR_MODEL         (default DEFAULT_MODEL)
  RWS_SELECTOR_MAX_SEARCHES  (default 20)
  RWS_REVIEWER_MODEL         (default DEFAULT_REVIEWER_MODEL)
"""

import datetime
import json
import os
import pathlib
import re
import time

SCRIPT_DIR = pathlib.Path(__file__).parent
PROMPT_FILE = SCRIPT_DIR / "rws_selector_prompt.md"
HISTORY_FILE = SCRIPT_DIR / "story_history.json"

DEFAULT_MODEL = "claude-fable-5-2"  # won the 2026-12-06 eval (see selector_eval/2026-12-06/report.md)
DEFAULT_REVIEWER_MODEL = "claude-sonnet-5-5"
DEFAULT_MAX_SEARCHES = 20
DEDUP_DAYS = 5          # a topic may not repeat within this many days
HISTORY_KEEP_DAYS = 14  # entries older than this are pruned

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "over", "into", "after",
    "new", "news", "report", "reports", "says", "plan", "bill", "act", "vote",
    "trump", "biden", "congress", "house", "senate", "president", "white",
    "federal", "national", "american", "americans", "state", "states", "us",
    "u.s.", "debate", "fight", "policy", "administration", "government", "gop",
    "republicans", "democrats", "republican", "democratic", "court", "law",
}


def _log(log, msg):
    if log:
        log(msg)


# ───────────────────────── history / dedup ─────────────────────────

def load_history():
    try:
        with open(HISTORY_FILE, "r") as f:
            return json.load(f).get("stories", [])
    except Exception:
        return []


def save_history(stories):
    data = {
        "_description": f"Tracks published story topics. Topics may not repeat within {DEDUP_DAYS} days. "
                        "Auto-updated by the RWS automation.",
        "stories": stories,
    }
    with open(HISTORY_FILE, "w") as f:
        json.dump(data, f, indent=2)


def add_to_history(date_str, slug, topic, title="", topic_id="", category="", keywords=None):
    """Append a published story to history and prune entries older than HISTORY_KEEP_DAYS."""
    stories = load_history()
    entry = {"date": date_str, "slug": slug, "topic": topic}
    if title:
        entry["title"] = title
    if topic_id:
        entry["topic_id"] = topic_id
    if category:
        entry["category"] = category
    if keywords:
        entry["keywords"] = list(keywords)
    stories.append(entry)
    cutoff = datetime.date.today() - datetime.timedelta(days=HISTORY_KEEP_DAYS)
    kept = []
    for s in stories:
        try:
            if datetime.date.fromisoformat(s.get("date", "")) >= cutoff:
                kept.append(s)
        except ValueError:
            continue
    save_history(kept)


def recent_entries(days=DEDUP_DAYS, today=None):
    """History entries from the last `days` days (inclusive of today)."""
    today = today or datetime.date.today()
    cutoff = today - datetime.timedelta(days=days)
    out = []
    for s in load_history():
        try:
            if datetime.date.fromisoformat(s.get("date", "")) >= cutoff:
                out.append(s)
        except ValueError:
            continue
    return out


def _tokens(text):
    words = re.findall(r"[a-z0-9][a-z0-9.\-]*", (text or "").lower())
    return {w for w in words if len(w) >= 3 and w not in _STOPWORDS}


def _entry_tokens(entry):
    parts = [entry.get("topic", ""), " ".join(entry.get("keywords", []) or []), entry.get("topic_id", "").replace("-", " ")]
    return _tokens(" ".join(parts))


def is_repeat(story, recent):
    """True if `story` covers a topic already published in `recent` (list of history entries).

    Matches on identical topic_id, or on strong keyword overlap (>=2 shared meaningful
    tokens covering at least half of the smaller keyword set).
    """
    tid = (story.get("topic_id") or "").strip().lower()
    s_tokens = _tokens(" ".join(story.get("topic_keywords", []) or [])) | _tokens(str(story.get("topic_id", "")).replace("-", " "))
    for e in recent:
        if tid and tid == (e.get("topic_id") or "").strip().lower():
            return True, e
        e_tokens = _entry_tokens(e)
        if not s_tokens or not e_tokens:
            continue
        shared = s_tokens & e_tokens
        if len(shared) >= 2 and len(shared) / min(len(s_tokens), len(e_tokens)) >= 0.5:
            return True, e
    return False, None


def filter_repeats(stories, recent, log=None):
    """Return (kept, dropped) where dropped is a list of (story, matching_history_entry)."""
    kept, dropped = [], []
    for s in stories:
        dup, match = is_repeat(s, recent)
        if dup:
            dropped.append((s, match))
            _log(log, f"  Dropped repeat topic: {s.get('slug')} (matches {match.get('slug')} on {match.get('date')})")
        else:
            kept.append(s)
    return kept, dropped


def recent_block(recent):
    if not recent:
        return "No topics have been covered in the last 5 days."
    lines = []
    for e in sorted(recent, key=lambda x: x.get("date", ""), reverse=True):
        label = e.get("title") or e.get("slug") or e.get("topic")
        lines.append(f"- {e.get('date')}: {label} [{e.get('topic', '')}]")
    return (
        f"## ALREADY COVERED IN THE LAST {DEDUP_DAYS} DAYS (HARD EXCLUSION)\n"
        "Do NOT select any story on the same underlying topic or event as these, even from a new angle. "
        "A genuinely separate issue is fine; a new chapter of the same saga is not.\n"
        + "\n".join(lines)
    )


# ───────────────────────── prompt + model call ─────────────────────────

def build_prompt(today, recent, max_searches):
    text = PROMPT_FILE.read_text()
    if "## SYSTEM" in text:
        text = text.split("## SYSTEM", 1)[1]
    return text.strip().format(
        today=today,
        recent_block=recent_block(recent),
        max_searches=max_searches,
    )


def _extract_array(text):
    """Find the JSON array of objects in `text`. Salvages complete objects if the array is truncated."""
    text = re.sub(r"```(?:json)?", "", text)
    dec = json.JSONDecoder()
    m = re.search(r"\[\s*\{", text)
    if not m:
        return None
    try:
        obj, _ = dec.raw_decode(text[m.start():])
        if isinstance(obj, list) and obj:
            return obj
    except json.JSONDecodeError:
        pass
    # Truncated or slightly malformed: decode object-by-object
    items, pos = [], m.start() + 1
    while True:
        nxt = text.find("{", pos)
        if nxt == -1:
            break
        try:
            obj, end = dec.raw_decode(text[nxt:])
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            items.append(obj)
        pos = nxt + end
    return items or None


def _usage_of(resp, meta):
    u = getattr(resp, "usage", None)
    if not u:
        return
    meta["input_tokens"] += getattr(u, "input_tokens", 0) or 0
    meta["output_tokens"] += getattr(u, "output_tokens", 0) or 0
    stu = getattr(u, "server_tool_use", None)
    if stu:
        meta["searches"] += getattr(stu, "web_search_requests", 0) or 0


def _run_selection_once(api_key, model=None, max_searches=None, recent=None, today=None, log=None, max_tokens=64000):
    """Call `model` with live web search. Returns (stories, meta) — stories is None on failure."""
    import anthropic

    model = model or os.environ.get("RWS_SELECTOR_MODEL") or DEFAULT_MODEL
    max_searches = int(max_searches or os.environ.get("RWS_SELECTOR_MAX_SEARCHES") or DEFAULT_MAX_SEARCHES)
    today = today or datetime.date.today().isoformat()
    recent = recent if recent is not None else recent_entries()

    system_prompt = build_prompt(today, recent, max_searches)
    user_prompt = f"Today is {today}. Research the news now and return the JSON array of 10 ranked stories."

    meta = {"model": model, "max_searches": max_searches, "searches": 0, "stop_reason": None,
            "input_tokens": 0, "output_tokens": 0, "seconds": 0.0, "error": None}
    client = anthropic.Anthropic(api_key=api_key)
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_searches}]
    messages = [{"role": "user", "content": user_prompt}]
    started = time.time()
    text = ""
    try:
        for i in range(16):
            with client.messages.stream(model=model, max_tokens=max_tokens, system=system_prompt,
                                        tools=tools, messages=messages) as stream:
                resp = stream.get_final_message()
            _usage_of(resp, meta)
            _log(log, f"[{model}] iteration {i + 1}: stop_reason={resp.stop_reason}")
            if resp.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": resp.content})
                continue
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
            meta["stop_reason"] = resp.stop_reason
            break
    except Exception as e:
        meta["error"] = str(e)
        meta["seconds"] = round(time.time() - started, 1)
        _log(log, f"[{model}] API error: {e}")
        return None, meta
    meta["seconds"] = round(time.time() - started, 1)

    stories = _extract_array(text)
    if not stories:
        meta["error"] = "no JSON array in response"
        meta["raw_text"] = text
        _log(log, f"[{model}] could not parse candidates: {text[:200]}")
        return None, meta
    stories = [s for s in stories if isinstance(s, dict)][:10]
    stories.sort(key=lambda s: (-(s.get("scores") or {}).get("total", 0), s.get("rank", 99)))
    for n, s in enumerate(stories, 1):
        s["rank"] = n
    _log(log, f"[{model}] {len(stories)} candidates, {meta['searches']} searches, {meta['seconds']}s")
    return stories, meta


MIN_CANDIDATES = 5


def run_selection(api_key, model=None, max_searches=None, recent=None, today=None, log=None):
    """Run the selection; retry once if the output was cut off or too few candidates came back."""
    stories, meta = None, None
    for attempt in (1, 2):
        stories, meta = _run_selection_once(api_key, model, max_searches, recent, today, log)
        # Some models cap output below 64k: fall back to 32k on a max_tokens rejection
        if stories is None and meta.get("error") and "max_tokens" in meta["error"]:
            stories, meta = _run_selection_once(api_key, model, max_searches, recent, today, log, max_tokens=32000)
        if stories and len(stories) >= MIN_CANDIDATES:
            break
        _log(log, f"Attempt {attempt}: only {len(stories or [])} usable candidates (stop_reason={meta.get('stop_reason')})"
                  + (" — retrying" if attempt == 1 else ""))
    meta["attempts"] = attempt
    return stories, meta


# ───────────────────────── editorial review ─────────────────────────

REVIEW_PROMPT = """You are the standards editor for Red White & Skewed. Below are candidate stories as JSON.
For EACH candidate decide PASS or FAIL against these rules.

PASS only if the story is mainly about a policy, law, ruling, vote, program, spending or strategy decision that
right- and left-leaning outlets are BOTH covering heavily with different framings, and reasonable people could disagree.

FAIL if it is mainly: a smear or one-sided attack on a person; a gaffe, insult or "said something dopey" story
(unless a concrete policy action is the real story); tabloid or sensational with no national policy consequence;
obviously false, petty or manufactured; a fake divide where both sides privately agree; single-sourced or unconfirmed;
or local human-interest with no national policy link.

Return ONLY a JSON array, one object per candidate, in the same order:
[{"rank": <rank>, "verdict": "PASS" or "FAIL", "reason": "one short sentence"}]

CANDIDATES:
"""


def review_candidates(api_key, stories, model=None, log=None):
    """Independent veto pass. Returns {rank: {"verdict":..., "reason":...}}; empty dict if the review failed."""
    import anthropic

    model = model or os.environ.get("RWS_REVIEWER_MODEL") or DEFAULT_REVIEWER_MODEL
    slim = [{k: s.get(k) for k in ("rank", "title", "what_happened", "policy_stakes",
                                    "right_coverage", "left_coverage", "exclusion_check")} for s in stories]
    try:
        client = anthropic.Anthropic(api_key=api_key)
        resp = client.messages.create(
            model=model, max_tokens=4000,
            messages=[{"role": "user", "content": REVIEW_PROMPT + json.dumps(slim, indent=1)}],
        )
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        arr = _extract_array(text)
        if not arr:
            _log(log, "Review: no parsable verdicts")
            return {}
        return {int(v.get("rank", 0)): v for v in arr if isinstance(v, dict)}
    except Exception as e:
        _log(log, f"Review error (continuing without veto): {e}")
        return {}


def choose_top(stories, verdicts):
    """Highest-ranked story whose review verdict is not FAIL. Returns (story, index_in_list) or (None, None)."""
    for idx, s in enumerate(stories):
        v = verdicts.get(s.get("rank"), {})
        if str(v.get("verdict", "PASS")).upper() != "FAIL":
            return s, idx
    return None, None


def select_daily(api_key, log=None, model=None):
    """Full pipeline for one day. Returns dict:
        stories   — surviving candidates (repeats removed), best first
        verdicts  — reviewer verdicts keyed by rank
        top_index — index into `stories` of the auto-pick (or None)
        meta      — model/usage info
    """
    recent = recent_entries()
    _log(log, f"Recent topics (last {DEDUP_DAYS}d): {len(recent)}")
    stories, meta = run_selection(api_key, recent=recent, log=log, model=model)
    if not stories:
        return None
    stories, dropped = filter_repeats(stories, recent, log=log)
    meta["dropped_repeats"] = [s.get("slug") for s, _ in dropped]
    if not stories:
        _log(log, "All candidates repeated recent topics")
        return {"stories": [], "verdicts": {}, "top_index": None, "meta": meta}
    verdicts = review_candidates(api_key, stories, log=log)
    for s in stories:
        v = verdicts.get(s.get("rank"))
        if v:
            s["review"] = {"verdict": v.get("verdict"), "reason": v.get("reason")}
    top, top_index = choose_top(stories, verdicts)
    if top is not None:
        _log(log, f"Auto-pick: #{top_index + 1} {top.get('slug')}")
    else:
        _log(log, "Reviewer rejected every candidate")
    return {"stories": stories, "verdicts": verdicts, "top_index": top_index, "meta": meta}

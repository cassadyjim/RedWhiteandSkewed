#!/usr/bin/env python3
"""
Compare models for the RWS story selector.

Runs the SAME prompt (rws_selector_prompt.md) against each candidate model with live
web search, then has an independent judge model grade every list against the RWS
rubric. Nothing is published or emailed.

Usage:
    python3 rws_selector_eval.py                                  # default model set
    python3 rws_selector_eval.py --models claude-opus-5-5,claude-sonnet-5-5
    python3 rws_selector_eval.py --searches 25 --judge claude-fable-5-2
    python3 rws_selector_eval.py --legacy                         # also run the OLD prompt on the current model

Outputs (selector_eval/<date>/): one JSON per model, judge.json and report.md.
Use --dry-run to print the plan without spending anything.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import time

import rws_selector as sel

SCRIPT_DIR = pathlib.Path(__file__).parent
DEFAULT_MODELS = ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"]
DEFAULT_JUDGE = "claude-fable-5-2"

JUDGE_PROMPT = """You are an impartial editorial judge for Red White & Skewed (RWS). Today is {today}.
RWS publishes ONE story a day showing how the right and left frame the same significant policy fight.

A great RWS story: moves policy or strategy (law, courts, redistricting, war, trade/tariffs, economy/jobs/housing,
regulation, budget, healthcare, immigration policy, tech regulation); is being fought over relentlessly by BOTH
right-leaning (Fox/Hannity/WSJ/NY Post) and left-leaning (CNN/MSNBC/NPR/NYT) media; has a real values disagreement;
is fresh (last 24-48h).
Disqualifying: smear or one-sided attack on a person; gaffes/insults/"dopey things said"; tabloid sensationalism;
obviously false or petty items; fake divides where both sides agree privately; unconfirmed rumors.

Below are candidate lists from several models (anonymized as A, B, C...). For each list grade EVERY story, then the list.

For each story give: policy (0-10), two_sided_heat (0-10), fresh (0-10), disqualified (true/false + 5-word reason).
For each list give: top_pick_quality (0-10, how good is rank #1 as the single story to auto-publish),
diversity (0-10), depth (0-10, would a thorough researcher have found these; are they specific and well-sourced),
violations (count of disqualified stories), overall (0-100), and a 2-sentence verdict.

Return ONLY JSON:
{{"lists": {{"A": {{"stories": [{{"rank":1,"policy":0,"two_sided_heat":0,"fresh":0,"disqualified":false,"note":""}}],
"top_pick_quality":0,"diversity":0,"depth":0,"violations":0,"overall":0,"verdict":""}}}}, "winner": "A", "reasoning": ""}}

LISTS:
{lists}
"""


def load_key():
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key.strip()
    env = SCRIPT_DIR / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("ANTHROPIC_API_KEY="):
                return line.split("=", 1)[1].strip().strip("\"'")
    return None


def url_stats(stories):
    urls = [u for s in stories for u in (s.get("evidence_urls") or []) if isinstance(u, str)]
    domains = {re.sub(r"^www\.", "", re.sub(r"https?://", "", u).split("/")[0]) for u in urls}
    return {"urls": len(urls), "domains": len(domains)}


def judge(api_key, today, results, judge_model):
    import anthropic
    labels = {}
    blocks = []
    for i, (model, data) in enumerate(results.items()):
        label = chr(65 + i)
        labels[label] = model
        slim = [{k: s.get(k) for k in ("rank", "title", "category", "what_happened", "policy_stakes",
                                        "right_coverage", "left_coverage", "evidence_urls")}
                for s in data["stories"]]
        blocks.append(f"=== LIST {label} ===\n{json.dumps(slim, indent=1)}")
    client = anthropic.Anthropic(api_key=api_key)
    resp = client.messages.create(
        model=judge_model, max_tokens=8000,
        messages=[{"role": "user", "content": JUDGE_PROMPT.format(today=today, lists="\n\n".join(blocks))}],
    )
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}", text, re.DOTALL)
    parsed = json.loads(m.group()) if m else {}
    return labels, parsed


def write_report(outdir, today, results, labels, judged, judge_model):
    lines = [f"# RWS selector model comparison — {today}", "",
             f"Judge: `{judge_model}` (lists anonymized). Same prompt, same live-search tool, no human edits.", "",
             "| Model | Judge overall | Top-pick | Diversity | Depth | Violations | Searches | Time | Tokens in/out | Evidence URLs (domains) |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    by_model = {labels[k]: v for k, v in (judged.get("lists") or {}).items()}
    for model, data in results.items():
        j = by_model.get(model, {})
        m = data["meta"]
        us = url_stats(data["stories"])
        lines.append(f"| {model} | {j.get('overall', '?')} | {j.get('top_pick_quality', '?')} | {j.get('diversity', '?')} | "
                     f"{j.get('depth', '?')} | {j.get('violations', '?')} | {m['searches']} | {m['seconds']}s | "
                     f"{m['input_tokens']}/{m['output_tokens']} | {us['urls']} ({us['domains']}) |")
    win = labels.get(judged.get("winner", ""), "?")
    lines += ["", f"**Judge's winner:** `{win}`", "", judged.get("reasoning", ""), ""]
    for model, data in results.items():
        j = by_model.get(model, {})
        lines += [f"## {model}", "", f"_{j.get('verdict', '')}_", ""]
        for s in data["stories"]:
            lines.append(f"{s.get('rank')}. **{s.get('title')}** ({s.get('category')}) — {s.get('what_happened', '')}")
        lines.append("")
    (outdir / "report.md").write_text("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", default=",".join(DEFAULT_MODELS))
    ap.add_argument("--judge", default=DEFAULT_JUDGE)
    ap.add_argument("--searches", type=int, default=sel.DEFAULT_MAX_SEARCHES)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    today = datetime.date.today().isoformat()
    print(f"Models: {models} | judge: {args.judge} | searches/run: {args.searches}")
    if args.dry_run:
        print("Dry run: no API calls made.")
        print(sel.build_prompt(today, sel.recent_entries(), args.searches)[:1500])
        return

    key = load_key()
    if not key:
        sys.exit("ANTHROPIC_API_KEY not found in environment or .env")

    outdir = SCRIPT_DIR / "selector_eval" / today
    outdir.mkdir(parents=True, exist_ok=True)
    recent = sel.recent_entries()
    results = {}
    for model in models:
        print(f"\n--- {model} ---")
        stories, meta = sel.run_selection(key, model=model, max_searches=args.searches, recent=recent, log=print)
        (outdir / f"{model}.json").write_text(json.dumps({"meta": meta, "stories": stories}, indent=2))
        if stories:
            kept, dropped = sel.filter_repeats(stories, recent)
            meta["repeats_in_list"] = len(dropped)
            results[model] = {"meta": meta, "stories": stories}
        else:
            print(f"{model} failed: {meta.get('error')}")

    if len(results) < 1:
        sys.exit("No model returned a usable list")
    print("\n--- judging ---")
    labels, judged = judge(key, today, results, args.judge)
    (outdir / "judge.json").write_text(json.dumps({"labels": labels, **judged}, indent=2))
    write_report(outdir, today, results, labels, judged, args.judge)
    print(f"\nReport: {outdir / 'report.md'}")


if __name__ == "__main__":
    main()

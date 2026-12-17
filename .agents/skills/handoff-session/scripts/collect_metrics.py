#!/usr/bin/env python3
"""Collect Antigravity session timeline & token metrics from transcript logs.

Reads the current conversation's transcript.jsonl (and optionally spawned subagent
transcripts) and emits:
  1. JSON metrics summary on stdout (unless --quiet).
  2. A Google Sheets `gsheets mutate batch` payload JSON file with:
     - Detailed sheet rows for `<tab_name>!A1`
     - Summary row append for `Summary!A1`

Never writes metrics artifacts inside the project workspace.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)


def parse_ts(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def load_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def collect_subagent_ids(rows: list[dict[str, Any]], self_id: str) -> list[str]:
    found: list[str] = []
    seen = {self_id.lower()}
    for r in rows:
        content = r.get("content", "")
        if r.get("type") == "GENERIC" and "Created the following subagent:" in content:
            for m in UUID_RE.findall(content):
                low = m.lower()
                if low not in seen:
                    seen.add(low)
                    found.append(low)
    return found


def inspect_tokens_only(path: Path) -> dict[str, Any]:
    rows = load_rows(path)
    by_model: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for r in rows:
        in_t = r.get("input_tokens", 0) or 0
        ca_t = r.get("cache_read_tokens", 0) or 0
        out_t = r.get("output_tokens", 0) or 0
        if in_t or ca_t or out_t:
            m = r.get("model") or "<internal>"
            by_model[m][0] += in_t
            by_model[m][1] += ca_t
            by_model[m][2] += out_t
            by_model[m][3] += 1
    tot_in = sum(v[0] for v in by_model.values())
    tot_ca = sum(v[1] for v in by_model.values())
    tot_out = sum(v[2] for v in by_model.values())
    return {
        "rows": len(rows),
        "by_model": {k: {"uncached_in": v[0], "cache_read": v[1], "out": v[2], "calls": v[3]} for k, v in by_model.items()},
        "uncached_in": tot_in,
        "cache_read": tot_ca,
        "output": tot_out,
        "non_cached": tot_in + tot_out,
        "total_all": tot_in + tot_ca + tot_out,
    }


def analyze_session(
    conversation_id: str,
    app_data_dir: Path,
    include_subagent_logs: bool,
) -> dict[str, Any]:
    main_log = app_data_dir / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    rows = load_rows(main_log)
    if not rows:
        raise RuntimeError(f"Empty transcript log: {main_log}")

    sub_ids = collect_subagent_ids(rows, conversation_id)
    sub_set = set(sub_ids)
    local_tz = dt.datetime.now().astimezone().tzinfo

    # Segment transcript into chronological events & clean timing
    turns: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for idx, r in enumerate(rows):
        src = r.get("source")
        typ = r.get("type")
        content = r.get("content", "")
        t = parse_ts(r["created_at"])
        is_sys = src == "SYSTEM" and typ == "SYSTEM_MESSAGE"
        if (src == "USER_EXPLICIT" and "<SYSTEM_MESSAGE>" not in content) or is_sys:
            if cur is not None:
                turns.append(cur)
            kind = (
                "subagent"
                if (is_sys and any(sid in content.lower() for sid in sub_set))
                else ("sys_other" if is_sys else "user")
            )
            cur = {"kind": kind, "start": t, "end": t, "idx": idx}
        elif src == "MODEL" and cur is not None:
            if t > cur["end"]:
                cur["end"] = t
    if cur is not None:
        turns.append(cur)

    # Error-filtered consecutive step timing (ignores >5m stalls and ERROR_MESSAGE stalls)
    orch_sec = 0.0
    sub_sec = 0.0
    err_sec = 0.0
    sys_wait_sec = 0.0
    user_gaps: list[tuple[dt.datetime, dt.datetime, float]] = []
    by_day: dict[str, dict[str, Any]] = {}

    def day_entry(d_str: str, t_local: dt.datetime) -> dict[str, Any]:
        if d_str not in by_day:
            by_day[d_str] = {
                "first": t_local,
                "last": t_local,
                "user_msgs": 0,
                "orch_sec": 0.0,
                "sub_sec": 0.0,
            }
        else:
            if t_local < by_day[d_str]["first"]:
                by_day[d_str]["first"] = t_local
            if t_local > by_day[d_str]["last"]:
                by_day[d_str]["last"] = t_local
        return by_day[d_str]

    for r in rows:
        tl = parse_ts(r["created_at"]).astimezone(local_tz)
        ent = day_entry(tl.date().isoformat(), tl)
        if r.get("source") == "USER_EXPLICIT" and "<SYSTEM_MESSAGE>" not in r.get("content", ""):
            ent["user_msgs"] += 1

    for a, b in zip(rows, rows[1:]):
        ta = parse_ts(a["created_at"])
        tb = parse_ts(b["created_at"])
        gap = max(0.0, (tb - ta).total_seconds())
        bs, bt, bc = b.get("source"), b.get("type"), b.get("content", "")
        at = a.get("type")
        day_key = ta.astimezone(local_tz).date().isoformat()
        if bt == "ERROR_MESSAGE" or at == "ERROR_MESSAGE":
            err_sec += gap
        elif bs == "SYSTEM" and bt == "SYSTEM_MESSAGE":
            if any(sid in bc.lower() for sid in sub_set):
                sub_sec += gap
                by_day[day_key]["sub_sec"] += gap
            else:
                sys_wait_sec += gap
        elif bs == "USER_EXPLICIT" and "<SYSTEM_MESSAGE>" not in bc:
            user_gaps.append((ta.astimezone(local_tz), tb.astimezone(local_tz), gap))
        elif bs == "MODEL" and gap <= 300.0:
            orch_sec += gap
            by_day[day_key]["orch_sec"] += gap

    orch_tokens = inspect_tokens_only(main_log)

    sub_tokens_total = {"uncached_in": 0, "cache_read": 0, "output": 0, "non_cached": 0, "total_all": 0}
    sub_accessible = 0
    sub_blocked = 0
    sub_details: list[dict[str, Any]] = []
    if include_subagent_logs:
        for sid in sub_ids:
            spath = app_data_dir / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                st = inspect_tokens_only(spath)
                sub_accessible += 1
                for k in sub_tokens_total:
                    sub_tokens_total[k] += st[k]
                sub_details.append({"id": sid, "accessible": True, **st})
            except OSError as exc:
                sub_blocked += 1
                sub_details.append({"id": sid, "accessible": False, "error": str(exc)})
    else:
        sub_blocked = len(sub_ids)

    start_local = parse_ts(rows[0]["created_at"]).astimezone(local_tz)
    end_local = parse_ts(rows[-1]["created_at"]).astimezone(local_tz)
    user_15m_sec = sum(g for _, _, g in user_gaps if g <= 900.0)
    user_30m_sec = sum(g for _, _, g in user_gaps if g <= 1800.0)
    long_pauses = [
        {
            "start": s.strftime("%Y-%m-%d %H:%M"),
            "end": e.strftime("%Y-%m-%d %H:%M"),
            "minutes": round(g / 60.0, 1),
        }
        for s, e, g in user_gaps
        if g > 1800.0
    ]

    combined_tokens = {
        k: orch_tokens[k] + sub_tokens_total[k]
        for k in ("uncached_in", "cache_read", "output", "non_cached", "total_all")
    }

    return {
        "conversation_id": conversation_id,
        "start_local": start_local.strftime("%Y-%m-%d %H:%M"),
        "end_local": end_local.strftime("%Y-%m-%d %H:%M"),
        "human_turns": sum(1 for t in turns if t["kind"] == "user"),
        "subagent_count": len(sub_ids),
        "subagent_ids": sub_ids,
        "subagent_tokens_accessible": sub_accessible,
        "subagent_tokens_blocked": sub_blocked,
        "orchestrator_active_min": round(orch_sec / 60.0, 1),
        "subagent_wall_min": round(sub_sec / 60.0, 1),
        "agent_total_min": round((orch_sec + sub_sec) / 60.0, 1),
        "user_15m_min": round(user_15m_sec / 60.0, 1),
        "user_30m_min": round(user_30m_sec / 60.0, 1),
        "error_stall_min": round(err_sec / 60.0, 1),
        "timer_wait_min": round(sys_wait_sec / 60.0, 1),
        "long_pauses": long_pauses,
        "by_day": [
            {
                "date": d,
                "first": v["first"].strftime("%H:%M"),
                "last": v["last"].strftime("%H:%M"),
                "user_msgs": v["user_msgs"],
                "orch_min": round(v["orch_sec"] / 60.0, 1),
                "sub_min": round(v["sub_sec"] / 60.0, 1),
            }
            for d, v in sorted(by_day.items())
        ],
        "orchestrator_tokens": orch_tokens,
        "subagent_tokens": sub_tokens_total,
        "combined_tokens": combined_tokens,
        "subagent_details": sub_details,
    }


def build_sheets_batch(
    metrics: dict[str, Any],
    session_code: str,
    title: str,
    tab_name: str,
    one_line_desc: str,
) -> list[dict[str, Any]]:
    tok = metrics["combined_tokens"]
    orch_tok = metrics["orchestrator_tokens"]
    sub_tok = metrics["subagent_tokens"]
    sub_note = (
        f"all {metrics['subagent_count']} subagents included"
        if metrics["subagent_tokens_blocked"] == 0
        else f"orchestrator only ({metrics['subagent_tokens_blocked']}/{metrics['subagent_count']} subagent logs restricted)"
    )

    detail_rows: list[list[Any]] = [
        ["Session Code", session_code, "Phase / Dialog Title", title],
        ["Conversation ID", metrics["conversation_id"], "Metrics Scope", sub_note],
        ["Start (Local)", metrics["start_local"], "End (Local)", metrics["end_local"]],
        ["Human Turns", metrics["human_turns"], "Spawned Subagents", metrics["subagent_count"]],
        ["Orchestrator Active (min)", metrics["orchestrator_active_min"], "Subagents Wall (min)", metrics["subagent_wall_min"]],
        ["Total Agent Active (min)", metrics["agent_total_min"], "Errors / Stalls Excl. (min)", metrics["error_stall_min"]],
        ["User Time <=15m Gaps (min)", metrics["user_15m_min"], "User Time <=30m Gaps (min)", metrics["user_30m_min"]],
        ["Uncached Input Tokens", tok["uncached_in"], "Cache Read Tokens", tok["cache_read"]],
        ["Output Tokens", tok["output"], "Non-Cached (In+Out)", tok["non_cached"]],
        ["Grand Total Tokens (incl. cache)", tok["total_all"], "One-Line Description", one_line_desc],
        [],
        ["Daily Timeline", "Window (Local)", "User Messages", "Orch Active (min)", "Subagents Wall (min)"],
    ]
    for day in metrics["by_day"]:
        detail_rows.append([
            day["date"],
            f"{day['first']}..{day['last']}",
            day["user_msgs"],
            day["orch_min"],
            day["sub_min"],
        ])

    detail_rows.append([])
    detail_rows.append(["Model Usage (Orchestrator)", "Calls", "Uncached In", "Cache Read", "Output", "Total incl. Cache"])
    for model_name, mv in sorted(orch_tok["by_model"].items()):
        detail_rows.append([
            model_name,
            mv["calls"],
            mv["uncached_in"],
            mv["cache_read"],
            mv["out"],
            mv["uncached_in"] + mv["cache_read"] + mv["out"],
        ])

    if metrics["subagent_count"] > 0:
        detail_rows.append([
            f"Subagents Aggregate ({metrics['subagent_tokens_accessible']}/{metrics['subagent_count']})",
            metrics["subagent_count"],
            sub_tok["uncached_in"],
            sub_tok["cache_read"],
            sub_tok["output"],
            sub_tok["total_all"],
        ])

    if metrics["long_pauses"]:
        detail_rows.append([])
        detail_rows.append(["Long Pauses >30m (Start -> End)", "Duration (min)"])
        for lp in metrics["long_pauses"]:
            detail_rows.append([f"{lp['start']} -> {lp['end']}", lp["minutes"]])

    summary_row = [
        session_code,
        title,
        metrics["conversation_id"],
        metrics["start_local"],
        metrics["end_local"],
        metrics["orchestrator_active_min"],
        metrics["subagent_wall_min"],
        metrics["agent_total_min"],
        metrics["user_15m_min"],
        metrics["user_30m_min"],
        tok["non_cached"],
        tok["cache_read"],
        tok["total_all"],
        tab_name,
        one_line_desc,
    ]

    return [
        {"op": "write", "range": f"'{tab_name}'!A1", "data": detail_rows},
        {"op": "append", "range": "Summary!A1", "data": [summary_row]},
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect Antigravity conversation metrics.")
    parser.add_argument("--conversation-id", default=os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""))
    parser.add_argument("--app-data-dir", default=os.environ.get("ANTIGRAVITY_APP_DATA_DIR", ""))
    parser.add_argument("--session-code", required=True, help="Short code e.g. D02")
    parser.add_argument("--title", required=True, help="Phase / Dialog title")
    parser.add_argument("--tab-name", required=True, help="Target tab name in Session Metrics sheet")
    parser.add_argument("--desc", required=True, help="One-sentence summary of the session")
    parser.add_argument("--include-subagent-logs", action="store_true", help="Attempt reading subagent transcripts")
    parser.add_argument("--out-batch", help="Optional path to write gsheets mutate batch JSON")
    args = parser.parse_args()

    if not args.conversation_id or not args.app_data_dir:
        print("Error: --conversation-id and --app-data-dir (or env vars) are required.", file=sys.stderr)
        return 2

    metrics = analyze_session(
        conversation_id=args.conversation_id,
        app_data_dir=Path(args.app_data_dir),
        include_subagent_logs=args.include_subagent_logs,
    )

    if args.out_batch:
        ops = build_sheets_batch(metrics, args.session_code, args.title, args.tab_name, args.desc)
        out_path = Path(args.out_batch)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(ops, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

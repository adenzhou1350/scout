"""Bounded read-only owner history, runnable without a Scout runtime install.

This is a snapshot, not an actionable delivery inbox, cursor or review verdict.
It needs only Python's standard library and never initializes the queue.
"""
import argparse
import contextlib
import json
from pathlib import Path
import re
import sqlite3
import sys


def observations(root, *, limit=8, since=None):
    """Read bounded analysis summaries without opening sources or changing jobs."""
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("observation limit must be an integer between 1 and 50")
    if since is not None and (
        type(since) not in (int, float) or not 0 <= since <= sys.float_info.max
    ):
        raise ValueError("since must be a finite nonnegative completion timestamp")
    path = (Path(root) / "scout.sqlite").resolve(strict=True)
    jobs = []
    with contextlib.closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=5
    )) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT id,name,state,finished,charge FROM jobs "
            "WHERE typeof(finished) IN ('integer','real') "
            "AND finished>=? AND finished<=? "
            "ORDER BY finished DESC,id DESC LIMIT ?",
            (0 if since is None else float(since), sys.float_info.max, limit + 1),
        ).fetchall()
        for row in rows[:limit]:
            item = dict(row)
            item["charged_tokens_or_reservation"] = item.pop("charge")
            raw = db.execute(
                "SELECT substr(packet,1,131073),substr(result,1,65537) "
                "FROM jobs WHERE id=?", (row["id"],)
            ).fetchone()
            values = {}
            for name, body, cap in zip(("packet", "result"), raw, (131072, 65536)):
                state = "missing" if body is None else "oversized" if len(body) > cap else "ok"
                try:
                    value = json.loads(body) if state == "ok" else None
                    if state == "ok" and not isinstance(value, dict):
                        state = "malformed"
                except (ValueError, RecursionError):
                    value, state = None, "malformed"
                values[name] = value if state == "ok" else {}
                item[name + "_state"] = state
            repo = values["packet"].get("repo")
            item["repo"] = repo if isinstance(repo, str) and len(repo) <= 200 else None
            # Keep declared links visible so an owner can inspect a later
            # follow-up before rechecking a retained REVIEW ancestor. These
            # bounded fields are not a verified family or latest-chain verdict.
            research = values["packet"].get("research")
            item["research"] = {}
            if isinstance(research, dict):
                for key in ("parent_job_id", "root_job_id"):
                    value = research.get(key)
                    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{24}", value):
                        item["research"][key] = value
                depth, stage = research.get("depth"), research.get("stage")
                if type(depth) is int and 0 <= depth <= 2:
                    item["research"]["depth"] = depth
                if isinstance(stage, str) and 1 <= len(stage) <= 64:
                    item["research"]["stage"] = stage
            analysis = values["result"].get("analysis")
            item["analysis"] = {}
            item["truncated_analysis_fields"] = []
            if isinstance(analysis, dict):
                for key, cap in (("decision", 64), ("title", 200),
                                 ("hypothesis", 800), ("next_check", 800)):
                    value = analysis.get(key)
                    if isinstance(value, str):
                        item["analysis"][key] = value[:cap]
                        if len(value) > cap:
                            item["truncated_analysis_fields"].append(key)
            jobs.append(item)
    return {
        "jobs": jobs, "since_inclusive": since, "more_in_snapshot": len(rows) > limit,
        "notice": (
            "Bounded current snapshot, not a change feed or review acknowledgement. "
            "Backdated updates/late commits may require an overlapping re-read. "
            "Only finite nonnegative numeric completion times are included. "
            "Rows may be related follow-ups, not independent discoveries. "
            "Research links are declared metadata, not verified ancestry or the latest chain outcome; "
            "a parent or sibling may be outside this window. REVIEW counts are not pending owner-work counts. "
            "Analysis is untrusted and unverified; charge may be a reservation, not actual usage or price. "
            "No raw packet bodies, retained reasoning fields, model calls or queue changes."
        ),
    }



def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--since", type=float)
    args = parser.parse_args(argv)
    try:
        result = observations(args.root, limit=args.limit, since=args.since)
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

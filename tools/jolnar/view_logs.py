#!/usr/bin/env python3
"""Private local viewer & CSV exporter for Jol-Nar Rules Bot query logs.

Reads `log#...` items from DynamoDB table `tirules-jolnar-state` in us-east-1.
Uses `boto3` if installed; otherwise falls back automatically to the `aws` CLI
(zero extra Python packages required).

Usage:
    python3 tools/jolnar/view_logs.py
    python3 tools/jolnar/view_logs.py --limit 50
    python3 tools/jolnar/view_logs.py --csv scratch/jolnar/query_logs.csv
"""
import argparse
import csv
import json
import shutil
import subprocess
import sys


def _parse_json_list(raw: dict | None) -> list[dict]:
    s = (raw or {}).get("S", "")
    if not s:
        return []
    try:
        val = json.loads(s)
        return val if isinstance(val, list) else []
    except json.JSONDecodeError:
        return []


def _parse_item(raw: dict) -> dict:
    return {
        "ts": (raw.get("ts") or {}).get("S", ""),
        "cost_usd": float((raw.get("cost_usd") or {}).get("N", "0")),
        "cached": bool((raw.get("cached") or {}).get("BOOL", False)),
        "scope": (raw.get("scope") or {}).get("S", "official"),
        "source": (raw.get("source") or {}).get("S", "web") or "web",
        "used_web_search": bool((raw.get("used_web_search") or {}).get("BOOL", False)),
        "feedback": (raw.get("feedback") or {}).get("S", ""),
        "feedback_up": int((raw.get("feedback_up") or {}).get("N", "0")),
        "feedback_down": int((raw.get("feedback_down") or {}).get("N", "0")),
        "confidence": (raw.get("confidence") or {}).get("S", ""),
        "confidence_text": (raw.get("confidence_text") or {}).get("S", ""),
        "uncertainty_reason": (raw.get("uncertainty_reason") or {}).get("S", ""),
        "answer_markdown": (raw.get("answer_markdown") or {}).get("S", ""),
        "web_sources": _parse_json_list(raw.get("web_sources")),
        "tirules_links": _parse_json_list(raw.get("tirules_links")),
        "corpus_version": (raw.get("corpus_version") or {}).get("S", ""),
        "query": (raw.get("query") or {}).get("S", ""),
    }


_COMPACT_PROJECTION = "pk, #ts, cost_usd, cached, #sc, #src, used_web_search, feedback, feedback_up, feedback_down, confidence, #q"
_COMPACT_ATTR_NAMES = {"#ts": "ts", "#sc": "scope", "#src": "source", "#q": "query"}


def _format_vote(r: dict) -> str:
    up = int(r.get("feedback_up") or 0)
    down = int(r.get("feedback_down") or 0)
    if up or down:
        return f"+{up}/-{down}"
    return r.get("feedback") or "-"


def _fetch_logs_boto3(table: str, region: str, include_answers: bool = False) -> list[dict]:
    import boto3

    ddb = boto3.client("dynamodb", region_name=region)
    items = []
    kwargs = {
        "TableName": table,
        "FilterExpression": "begins_with(pk, :prefix)",
        "ExpressionAttributeValues": {":prefix": {"S": "log#"}},
    }
    if not include_answers:
        kwargs["ProjectionExpression"] = _COMPACT_PROJECTION
        kwargs["ExpressionAttributeNames"] = _COMPACT_ATTR_NAMES
    while True:
        resp = ddb.scan(**kwargs)
        for raw in resp.get("Items", []):
            items.append(_parse_item(raw))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return items


def _fetch_logs_cli(table: str, region: str, include_answers: bool = False) -> list[dict]:
    aws_bin = shutil.which("aws")
    if not aws_bin:
        sys.exit(
            "Error: Neither Python 'boto3' nor the 'aws' CLI is available.\n"
            "Install boto3 (e.g. `uv pip install --python scratch/jolnar/.venv/bin/python boto3`) "
            "or install the AWS CLI."
        )
    items = []
    expr_vals = json.dumps({":prefix": {"S": "log#"}})
    attr_names = json.dumps(_COMPACT_ATTR_NAMES)
    last_key = None
    while True:
        cmd = [
            aws_bin, "dynamodb", "scan",
            "--table-name", table,
            "--region", region,
            "--filter-expression", "begins_with(pk, :prefix)",
            "--expression-attribute-values", expr_vals,
            "--output", "json",
        ]
        if not include_answers:
            cmd.extend([
                "--projection-expression", _COMPACT_PROJECTION,
                "--expression-attribute-names", attr_names,
            ])
        if last_key is not None:
            cmd.extend(["--exclusive-start-key", json.dumps(last_key)])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            sys.exit(f"Error running `aws dynamodb scan`:\n{err}")
        resp = json.loads(proc.stdout or "{}")
        for raw in resp.get("Items", []):
            items.append(_parse_item(raw))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
    return items


def fetch_logs(table: str, region: str, include_answers: bool = False) -> list[dict]:
    try:
        import boto3  # noqa: F401
        items = _fetch_logs_boto3(table, region, include_answers=include_answers)
    except ImportError:
        items = _fetch_logs_cli(table, region, include_answers=include_answers)
    items.sort(key=lambda r: r["ts"], reverse=True)
    return items


def main():
    ap = argparse.ArgumentParser(description="View or export Jol-Nar Rules Bot query logs.")
    ap.add_argument("--table", default="tirules-jolnar-state")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--limit", type=int, default=100, help="Print only the newest N rows, newest last (0 = all)")
    ap.add_argument("--source", choices=["web", "discord"], default=None, help="Filter to web or discord rows")
    ap.add_argument("--feedback", choices=["up", "down"], default=None, help="Filter to thumbs up or down rows")
    ap.add_argument("-a", "--show-answers", action="store_true", help="Fetch and print full saved answers")
    ap.add_argument("--csv", dest="csv_path", default=None, help="Optional path to export all rows as CSV")
    args = ap.parse_args()

    include_answers = bool(args.show_answers or args.csv_path)
    rows = fetch_logs(args.table, args.region, include_answers=include_answers)
    total_cost = sum(r["cost_usd"] for r in rows)
    cached_cnt = sum(1 for r in rows if r["cached"])
    discord_cnt = sum(1 for r in rows if r["source"] == "discord")
    up_cnt = sum(1 for r in rows if r["feedback"] == "up" or r["feedback_up"] > 0)
    down_cnt = sum(1 for r in rows if r["feedback"] == "down" or r["feedback_down"] > 0)
    print(
        f"Total logged queries: {len(rows)} (discord: {discord_cnt}, cached: {cached_cnt}, up: {up_cnt}, down: {down_cnt}) "
        f"| Total cost: ${total_cost:.4f}\n"
    )

    if args.source:
        rows = [r for r in rows if r["source"] == args.source]

    if args.feedback == "up":
        rows = [r for r in rows if r["feedback"] == "up" or r["feedback_up"] > 0]
    elif args.feedback == "down":
        rows = [r for r in rows if r["feedback"] == "down" or r["feedback_down"] > 0]

    if args.csv_path:
        csv_fields = ["ts", "cost_usd", "cached", "scope", "source", "used_web_search", "confidence", "confidence_text", "feedback", "feedback_up", "feedback_down", "query", "answer_markdown"]
        with open(args.csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=csv_fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        print(f"Exported {len(rows)} rows to {args.csv_path}\n")

    # Rows are newest first: keep the newest --limit rows, then print them oldest first so the newest is at the bottom.
    shown = (rows if args.limit == 0 else rows[:args.limit])[::-1]
    if not shown:
        print("(No matching logged queries.)")
        return

    if args.show_answers:
        for r in shown:
            vote = _format_vote(r)
            conf = r["confidence_text"] or r["confidence"] or "-"
            print("=" * 80)
            print(
                f"{r['ts']} | ${r['cost_usd']:.4f} | src={r['source']} | scope={r['scope']} | conf={conf} "
                f"| vote={vote} | cache={'yes' if r['cached'] else 'no'} | web={'yes' if r['used_web_search'] else 'no'}"
            )
            print(f"Q: {r['query']}")
            if r["uncertainty_reason"]:
                print(f"Uncertainty: {r['uncertainty_reason']}")
            print("-" * 80)
            print(r["answer_markdown"] or "(no saved answer for this row)")
            if r["web_sources"]:
                print("\nWeb sources:")
                for s in r["web_sources"]:
                    print(f"  - {s.get('title', '')}: {s.get('url', '')}")
            if r["tirules_links"]:
                print("\ntirules2.com reference links:")
                for ln in r["tirules_links"]:
                    cit = f" [{ln['citations']}]" if ln.get("citations") else ""
                    print(f"  - {ln.get('title', '')}{cit}: {ln.get('url', '')}")
            print()
        return

    print(f"{'TIMESTAMP':20s} | {'COST':>8s} | {'CACHE':5s} | {'SOURCE':7s} | {'SCOPE':8s} | {'WEB':3s} | {'CONF':6s} | {'VOTE':7s} | QUERY")
    print("-" * 129)
    for r in shown:
        q = r["query"].replace("\n", " ")
        vote = _format_vote(r)
        conf = r["confidence"] or "-"
        print(
            f"{r['ts']:20s} | ${r['cost_usd']:7.4f} | {'yes' if r['cached'] else 'no':5s} | "
            f"{r['source']:7s} | {r['scope']:8s} | {'yes' if r['used_web_search'] else 'no':3s} | {conf:6s} | {vote:7s} | {q}"
        )


if __name__ == "__main__":
    main()

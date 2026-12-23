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


def _parse_item(raw: dict) -> dict:
    return {
        "ts": (raw.get("ts") or {}).get("S", ""),
        "cost_usd": float((raw.get("cost_usd") or {}).get("N", "0")),
        "cached": bool((raw.get("cached") or {}).get("BOOL", False)),
        "scope": (raw.get("scope") or {}).get("S", "official"),
        "used_web_search": bool((raw.get("used_web_search") or {}).get("BOOL", False)),
        "feedback": (raw.get("feedback") or {}).get("S", ""),
        "query": (raw.get("query") or {}).get("S", ""),
    }


def _fetch_logs_boto3(table: str, region: str) -> list[dict]:
    import boto3

    ddb = boto3.client("dynamodb", region_name=region)
    items = []
    kwargs = {
        "TableName": table,
        "FilterExpression": "begins_with(pk, :prefix)",
        "ExpressionAttributeValues": {":prefix": {"S": "log#"}},
    }
    while True:
        resp = ddb.scan(**kwargs)
        for raw in resp.get("Items", []):
            items.append(_parse_item(raw))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return items


def _fetch_logs_cli(table: str, region: str) -> list[dict]:
    aws_bin = shutil.which("aws")
    if not aws_bin:
        sys.exit(
            "Error: Neither Python 'boto3' nor the 'aws' CLI is available.\n"
            "Install boto3 (e.g. `uv pip install --python scratch/jolnar/.venv/bin/python boto3`) "
            "or install the AWS CLI."
        )
    items = []
    expr_vals = json.dumps({":prefix": {"S": "log#"}})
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


def fetch_logs(table: str, region: str) -> list[dict]:
    try:
        import boto3  # noqa: F401
        items = _fetch_logs_boto3(table, region)
    except ImportError:
        items = _fetch_logs_cli(table, region)
    items.sort(key=lambda r: r["ts"], reverse=True)
    return items


def main():
    ap = argparse.ArgumentParser(description="View or export Jol-Nar Rules Bot query logs.")
    ap.add_argument("--table", default="tirules-jolnar-state")
    ap.add_argument("--region", default="us-east-1")
    ap.add_argument("--limit", type=int, default=100, help="Max rows to print (0 = all)")
    ap.add_argument("--feedback", choices=["up", "down"], default=None, help="Filter to thumbs up or down rows")
    ap.add_argument("--csv", dest="csv_path", default=None, help="Optional path to export all rows as CSV")
    args = ap.parse_args()

    rows = fetch_logs(args.table, args.region)
    total_cost = sum(r["cost_usd"] for r in rows)
    cached_cnt = sum(1 for r in rows if r["cached"])
    up_cnt = sum(1 for r in rows if r["feedback"] == "up")
    down_cnt = sum(1 for r in rows if r["feedback"] == "down")
    print(
        f"Total logged queries: {len(rows)} (cached: {cached_cnt}, up: {up_cnt}, down: {down_cnt}) "
        f"| Total cost: ${total_cost:.4f}\n"
    )

    if args.feedback:
        rows = [r for r in rows if r["feedback"] == args.feedback]

    if args.csv_path:
        with open(args.csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f, fieldnames=["ts", "cost_usd", "cached", "scope", "used_web_search", "feedback", "query"]
            )
            writer.writeheader()
            writer.writerows(rows)
        print(f"Exported {len(rows)} rows to {args.csv_path}\n")

    shown = rows if args.limit == 0 else rows[:args.limit]
    if not shown:
        print("(No matching logged queries.)")
        return

    print(f"{'TIMESTAMP':20s} | {'COST':>8s} | {'CACHE':5s} | {'SCOPE':8s} | {'WEB':3s} | {'VOTE':4s} | QUERY")
    print("-" * 107)
    for r in shown:
        q = r["query"].replace("\n", " ")
        vote = r["feedback"] or "-"
        print(
            f"{r['ts']:20s} | ${r['cost_usd']:7.4f} | {'yes' if r['cached'] else 'no':5s} | "
            f"{r['scope']:8s} | {'yes' if r['used_web_search'] else 'no':3s} | {vote:4s} | {q}"
        )


if __name__ == "__main__":
    main()

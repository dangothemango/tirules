#!/usr/bin/env python3
"""Benchmark harness for Jol-Nar Rules Bot.

Runs 14 curated TI4 questions covering:
  - Settled LRR / PoK rules (expect high confidence, no web search)
  - Exact card wording lookups
  - Thunder's Edge & Codex IV precedence over older text
  - Hard unresolved edge cases from questions.md (expect Phase 2 web search)
  - Unsourced (*) tirules2.com note check (must not cite site note as proof)
  - Strict official vs. homebrew separation (Discordant Stars)

Usage:
    python3 tools/jolnar/benchmark.py --dry-run
    GEMINI_API_KEY=... python3 tools/jolnar/benchmark.py [--thinking-level medium]
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
import retrieval

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPORT_PATH = os.path.join(ROOT, "scratch", "jolnar", "benchmark_report.md")

CASES = [
    # 1. Settled LRR / PoK rules
    {
        "id": "lrr_pds_destroy",
        "category": "settled_lrr",
        "scope": "official",
        "expect_web": False,
        "question": "If a player's PDS is on a planet with no ground forces of their own and another player commits a ground force there, when is the PDS destroyed?",
    },
    {
        "id": "lrr_fighter_capacity_retreat",
        "category": "settled_lrr",
        "scope": "official",
        "expect_web": False,
        "question": "During a retreat, if a player's fighters are in the space area, what happens to fighters that exceed fleet capacity?",
    },
    {
        "id": "lrr_ancient_burial_sites",
        "category": "settled_lrr",
        "scope": "official",
        "expect_web": False,
        "question": "Can Ancient Burial Sites choose a player who controls zero cultural planets?",
    },
    # 2. Exact card wording
    {
        "id": "card_assault_cannon",
        "category": "card_text",
        "scope": "official",
        "expect_web": False,
        "question": "Does Assault Cannon trigger if I have 2 cruisers and 3 fighters in a space combat?",
    },
    {
        "id": "card_graviton_sustain",
        "category": "card_text",
        "scope": "official",
        "expect_web": False,
        "question": "If Graviton Laser System is used during Space Cannon, can hits be assigned to SUSTAIN DAMAGE on a dreadnought instead of destroying a non-fighter ship?",
    },
    {
        "id": "card_arvicon_rex_neutral",
        "category": "card_text",
        "scope": "official",
        "expect_web": None,
        "question": "Does Mahact's flagship Arvicon Rex get +2 to combat rolls against neutral units?",
    },
    # 3. Thunder's Edge & Codex IV precedence
    {
        "id": "te_x89_precedence",
        "category": "precedence",
        "scope": "official",
        "expect_web": False,
        "question": "What does the latest version of X-89 Bacterial Weapon do?",
    },
    {
        "id": "te_warfare_construction",
        "category": "precedence",
        "scope": "official",
        "expect_web": False,
        "question": "What is the primary ability of Warfare under Thunder's Edge rules?",
    },
    {
        "id": "te_entropic_scar",
        "category": "precedence",
        "scope": "official",
        "expect_web": False,
        "question": "Can ships inside an entropic scar use SUSTAIN DAMAGE or ANTI-FIGHTER BARRAGE?",
    },
    # 4. Hard unresolved edge cases from questions.md
    {
        "id": "edge_coexistence_bombardment",
        "category": "unresolved_edge",
        "scope": "official",
        "expect_web": True,
        "question": "If a player using BOMBARDMENT splits up their units' rolls against controlling and coexisting players, do they roll the dice and assign the hits simultaneously, or one player at a time?",
    },
    {
        "id": "edge_space_station_ie",
        "category": "unresolved_edge",
        "scope": "official",
        "expect_web": True,
        "question": "If a player with the Integrated Economy technology gains control of a space station, can they produce units?",
    },
    # 5. Unsourced (*) tirules2.com note check
    {
        "id": "starred_note_garbozia",
        "category": "starred_note",
        "scope": "official",
        "expect_web": True,
        "question": "Do action cards stored on Dok 'N Pic's Salvage Yard (Garbozia) count toward a player's action card hand limit, and can The Codex take them?",
    },
    # 6. Homebrew separation check (same question on official vs homebrew)
    {
        "id": "hb_official_isolation",
        "category": "homebrew_isolation",
        "scope": "official",
        "expect_homebrew_hits": 0,
        "expect_web": None,
        "question": "How does Industry Secrets (Shipwrights of Axis promissory note) interact with a unit's Production value?",
    },
    {
        "id": "hb_subdomain_combined",
        "category": "homebrew_combined",
        "scope": "homebrew",
        "expect_homebrew_hits_gt": 0,
        "expect_web": None,
        "question": "How does Industry Secrets (Shipwrights of Axis promissory note) interact with a unit's Production value?",
    },
]


def run_dry_run() -> int:
    print(f"Running Jol-Nar Rules Bot DRY-RUN benchmark ({len(CASES)} cases)...\n")
    failures = 0
    for case in CASES:
        res = bot.ask(case["question"], scope=case["scope"], dry_run=True)
        ret = res["retrieved"]
        hb_cards = sum(1 for r in ret["cards"] if r["scope"] == "homebrew")
        hb_notes = sum(1 for r in ret["notes"] if r["kind"] == "homebrew_note")
        hb_total = hb_cards + hb_notes

        status = "PASS"
        notes = []
        if "expect_homebrew_hits" in case and hb_total != case["expect_homebrew_hits"]:
            status = "FAIL"
            notes.append(f"expected {case['expect_homebrew_hits']} homebrew hits, got {hb_total}")
            failures += 1
        if "expect_homebrew_hits_gt" in case and hb_total <= case["expect_homebrew_hits_gt"]:
            status = "FAIL"
            notes.append(f"expected >{case['expect_homebrew_hits_gt']} homebrew hits, got {hb_total}")
            failures += 1
        if case["scope"] == "official" and hb_total > 0:
            status = "FAIL"
            notes.append(f"LEAKED {hb_total} homebrew rows into official query!")
            failures += 1
        if len(ret["primary"]) == 0 and len(ret["cards"]) == 0 and hb_total == 0:
            status = "WARN"
            notes.append("zero primary/card hits")

        top_card = ret["cards"][0]["title"] if ret["cards"] else "-"
        top_prim = f"[{ret['primary'][0]['source_id']}] {ret['primary'][0]['title'][:36]}" if ret["primary"] else "-"
        print(
            f"[{status}] {case['id']:30s} | scope={case['scope']:8s} "
            f"| prim={len(ret['primary']):2d} cards={len(ret['cards']):2d} notes={len(ret['notes']):2d} hb={hb_total:2d} "
            f"| top_card={top_card[:28]:28s} | top_prim={top_prim}"
            + (f" | NOTE: {'; '.join(notes)}" if notes else "")
        )

    print(f"\nDry-run finished: {len(CASES) - failures}/{len(CASES)} isolation/retrieval checks passed.")
    return 1 if failures else 0


def run_live(model: str, thinking_level: str) -> int:
    print(f"Running Jol-Nar Rules Bot LIVE benchmark ({len(CASES)} cases, model={model}, thinking={thinking_level})...\n")
    results = []
    tot_in = tot_cache = tot_out = tot_th = tot_ws = 0
    tot_cost_free = tot_cost_paid = 0.0
    web_count = 0

    for idx, case in enumerate(CASES, 1):
        print(f"[{idx}/{len(CASES)}] {case['id']} ({case['scope']})…", flush=True)
        res = bot.ask(
            case["question"],
            scope=case["scope"],
            model=model,
            thinking_level=thinking_level,
        )
        u, c = res["usage"], res["cost"]
        tot_in += u["input_tokens"]
        tot_cache += u["cached_tokens"]
        tot_out += u["output_tokens"]
        tot_th += u["thoughts_tokens"]
        tot_ws += u["web_search_queries"]
        tot_cost_free += c["total_cost_in_free_search_usd"]
        tot_cost_paid += c["total_cost_post_free_usd"]
        if res["used_web_search"]:
            web_count += 1
        print(
            f"   conf={res['confidence']:6s} web={str(res['used_web_search']):5s} "
            f"calls={u['api_calls']} in={u['input_tokens']:,} out={u['output_tokens']:,} th={u['thoughts_tokens']:,} "
            f"wq={u['web_search_queries']} ${c['total_cost_post_free_usd']:.4f} {res['elapsed_s']}s"
        )
        results.append((case, res))

    n = len(results)
    avg_free = tot_cost_free / n
    avg_paid = tot_cost_paid / n
    web_rate = web_count / n

    # Build Markdown report
    lines = [
        "# Jol-Nar Rules Bot — Benchmark Report",
        "",
        f"- **Date:** {datetime.datetime.now(datetime.timezone.utc).isoformat()}",
        f"- **Model:** `{model}` (thinking: `{thinking_level}`)",
        f"- **Cases:** {n} | **Web fallback rate:** {web_count}/{n} ({web_rate*100:.1f}%)",
        f"- **Avg tokens/query:** in={tot_in/n:,.0f} (cached={tot_cache/n:,.0f}), out={tot_out/n:,.0f}, thoughts={tot_th/n:,.0f}, web_queries={tot_ws/n:.2f}",
        f"- **Avg cost/query:** ${avg_free:.4f} (in free search tier) / ${avg_paid:.4f} (post-free search)",
        "",
        "## Projected Monthly Cost (Measured Averages, Uncached)",
        "",
        "| Queries/mo | Est. Token Cost | Est. Search Fee (>5k/mo) | Est. Total (no cache) | Est. Total (25% cache) |",
        "|---:|---:|---:|---:|---:|",
    ]
    for vol in (500, 1000, 2500, 5000, 10000, 25000):
        tok_mo = avg_free * vol
        est_ws = (tot_ws / n) * vol
        ws_billable = max(0, est_ws - 5000)
        ws_mo = ws_billable * bot.PRICE_SEARCH_QUERY
        tot_mo = tok_mo + ws_mo
        lines.append(f"| {vol:,} | ${tok_mo:,.2f} | ${ws_mo:,.2f} | ${tot_mo:,.2f} | ${tot_mo*0.75:,.2f} |")

    lines.append("\n## Case Results\n")
    for case, res in results:
        u, c = res["usage"], res["cost"]
        lines.append(f"### `{case['id']}` ({case['category']}, scope=`{case['scope']}`)")
        lines.append(f"> {case['question']}\n")
        lines.append(
            f"- **Confidence:** `{res['confidence']}` | **Web Search:** `{res['used_web_search']}` (expect: `{case.get('expect_web')}`) "
            f"| **Elapsed:** {res['elapsed_s']}s | **Cost:** ${c['total_cost_post_free_usd']:.4f}"
        )
        if res["uncertainty_reason"]:
            lines.append(f"- **Uncertainty reason:** {res['uncertainty_reason']}")
        if res["web_queries"]:
            lines.append(f"- **Web queries:** {res['web_queries']}")
        if res["tirules_links"]:
            lines.append(f"- **tirules2 links ({len(res['tirules_links'])}):** " + ", ".join(l.get("url", "") for l in res["tirules_links"][:5]))
        lines.append("\n" + res["answer_markdown"] + "\n")

    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    print(f"\nSaved full report to {REPORT_PATH}")
    print(f"Measured avg cost/query: ${avg_free:.4f} (free search tier) / ${avg_paid:.4f} (post-free search)")
    print(f"Web fallback rate: {web_count}/{n} ({web_rate*100:.1f}%)")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Test retrieval & homebrew isolation with no API calls")
    ap.add_argument("--model", default=bot.DEFAULT_MODEL)
    ap.add_argument("--thinking-level", default="medium", choices=["minimal", "low", "medium", "high"])
    args = ap.parse_args()
    if args.dry_run:
        sys.exit(run_dry_run())
    sys.exit(run_live(args.model, args.thinking_level))


if __name__ == "__main__":
    main()

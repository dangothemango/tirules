#!/usr/bin/env python3
"""Weekly QA audit for Jol-Nar Rules Bot query logs.

Reads recent `log#...` records from DynamoDB (`tirules-jolnar-state`), runs
zero-cost deterministic checks (consistency clusters, health, accuracy guards,
retrieval misses, legibility), optionally sends a prioritized sample of Q&As
alongside official corpus excerpts to Gemini for batched review, and optionally
runs live consistency canary pairs.

Pure Python stdlib (zero extra dependencies). Uses `boto3` if installed, else
falls back automatically to the `aws` CLI.

Usage:
    python3 tools/jolnar/audit_answers.py --days 7 --no-ai
    python3 tools/jolnar/audit_answers.py --days 7 --report audit_report.md
    python3 tools/jolnar/audit_answers.py --days 7 --run-canaries --report audit_report.md
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
import retrieval
import state
import view_logs

GEMINI_KEY_PARAM = os.environ.get("GEMINI_KEY_PARAM", "/tirules/jolnar/gemini-api-key")
BGG_TOKEN_PARAM = os.environ.get("BGG_TOKEN_PARAM", "/tirules/jolnar/bgg-api-token")
BRAVE_KEY_PARAM = os.environ.get("BRAVE_KEY_PARAM", "/tirules/jolnar/brave-api-key")

_CLUSTER_STOP_WORDS = frozenset({
    "if", "i", "you", "my", "your", "can", "do", "does", "how", "what", "when",
    "where", "why", "is", "are", "it", "to", "of", "in", "on", "for", "with",
    "from", "by", "at", "or", "and", "that", "this", "they", "them", "there",
    "about", "have", "has", "use", "using", "used", "work", "works", "still",
    "even", "though",
})

_AMBIGUOUS_MARKERS = (
    "competing",
    "strict raw",
    "alternative",
    "counter",
    "interpretation",
    "reading",
    "on the other hand",
    "however",
    "both",
    "versus",
    "vs.",
)

_TIRULES_PROOF_RE = re.compile(
    r"\b(?:according to|per|confirmed by|proven by|states on)\s+(?:the\s+)?(?:https?://)?(?:www\.)?tirules2?\.com\b",
    re.I,
)
_STRAY_TAG_RE = re.compile(r"</?(?:confidence|discord_summary)\s*>", re.I)
_BLOCK_SPLIT_RE = re.compile(r"\n\s*\n|\n(?=\s*(?:#{1,6}\s|[-*+\u2022]\s|\d+\.\s|>))")
_MD_STRUCTURE_RE = re.compile(r"(?m)^(?:#{1,6}\s+|[-*+\u2022]\s+|\d+\.\s+)")

_VERDICT_AMBIGUOUS_RE = re.compile(
    r"\b(?:ambiguous|unresolved|unclear|no official ruling|competing interpretation|lean(?:s|ing)?\b|probably\s+(?:yes|no)|likely\s+(?:yes|no))\b",
    re.I,
)
_VERDICT_YES_RE = re.compile(
    r"^(?:\s*#+\s*[^\n]*\n+)?\s*(?:1\.\s*\*{0,2}answer\s*&?\s*verdict\*{0,2}\s*:?\s*\n+)?\s*[\*_`]*\s*(?:short answer\s*:\s*|verdict\s*:\s*)?[\*_`]*\s*\byes\b",
    re.I,
)
_VERDICT_NO_RE = re.compile(
    r"^(?:\s*#+\s*[^\n]*\n+)?\s*(?:1\.\s*\*{0,2}answer\s*&?\s*verdict\*{0,2}\s*:?\s*\n+)?\s*[\*_`]*\s*(?:short answer\s*:\s*|verdict\s*:\s*)?[\*_`]*\s*\bno\b",
    re.I,
)

_PRIORITY_RANK = {"P1": 0, "P2": 1, "P3": 2}
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
MAX_REPORT_CHARS = 60_000

CONSISTENCY_CANARIES = [
    {
        "name": "Lone PDS vs. Invasion",
        "expected_confidence": "high",
        "expected_web_search": False,
        "questions": [
            "If I have a lone PDS on a planet with no infantry and an opponent invades, can my PDS fire Space Cannon Defense before it is destroyed?",
            "Does an undefended PDS still get to shoot Space Cannon Defense against invading ground forces before being destroyed?",
        ],
    },
    {
        "name": "Argent Wing Transfer + Infantry Transport",
        "expected_confidence": "medium",
        "expected_web_search": True,
        "questions": [
            "If I use the Argent breakthrough, can I still move infantry from planets with the ships into and out of the relevant systems even though they have command tokens on them?",
            "When using Wing Transfer (Argent Flight breakthrough), can ships pick up and carry infantry from planets in systems that have my command tokens?",
        ],
    },
]

_JUDGE_SYSTEM_PROMPT = """You are a strict QA reviewer auditing recent answers from **Jol-Nar Rules Bot** (a Twilight Imperium 4th Edition rules assistant backed by SQLite FTS5 + Gemini + BGG forum backup).

Evaluate the provided Q&A records against the attached official ground-truth excerpts (cards & LRR/TE rules).
Focus on:
1. **Accuracy** — Did the answer apply the right card text, timing words ("when" vs "after", "must" vs "may"), and newest official era (Thunder's Edge `[7]`, Codex 4.5 `[15]`)? Did it avoid treating `tirules2.com` notes as proof?
2. **Consistency** — Are similar questions rated consistently, and do `medium`/`low` rulings avoid claiming unwarranted `high` confidence?
3. **Legibility** — Is the verdict clear and concise, free of stray tags or walls of text? When ambiguous (`medium`/`low`), does it clearly present **both competing interpretations**?

Respond ONLY with valid JSON matching this schema (no markdown fences):
{
  "executive_summary": "2-4 sentence summary of overall quality and biggest opportunity.",
  "scores": {
    "accuracy": 1,
    "consistency": 1,
    "legibility": 1
  },
  "flagged_answers": [
    {
      "id": "exact item id from input (e.g. Q1)",
      "issue": "specific inaccuracy, inconsistency, or legibility problem",
      "suggested_fix": "concrete fix for the answer or prompt/retrieval"
    }
  ],
  "system_improvements": [
    {
      "priority": "P1" | "P2" | "P3",
      "area": "prompt" | "retrieval" | "cache" | "formatting" | "corpus" | "cost" | "site_notes",
      "target_file": "e.g. tools/jolnar/bot.py or tools/jolnar/retrieval.py",
      "title": "short actionable title",
      "recommendation": "exact concrete change to make",
      "evidence": "which audited item(s) motivate this"
    }
  ],
  "proposed_regression_tests": [
    {
      "question": "TI4 rules question to test",
      "expected_confidence": "high" | "medium" | "low",
      "expected_behavior": "what the bot should get right"
    }
  ]
}
Scores are integers from 1 (poor) to 5 (excellent). Only flag genuinely meaningful issues; return empty arrays where nothing needs attention."""


def filter_rows_by_days(
    rows: list[dict],
    days: int,
    *,
    now: datetime.datetime | None = None,
) -> list[dict]:
    """Keep rows whose ISO-8601 UTC timestamp falls within the last `days` days."""
    eff_days = int(days or 0)
    if eff_days <= 0:
        return list(rows)
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=datetime.timezone.utc)
    cutoff = (ref - datetime.timedelta(days=eff_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [r for r in rows if str(r.get("ts") or "") >= cutoff]


def _content_tokens(question: str) -> set[str]:
    norm = state.normalize_question_for_cache(question)
    return {t for t in norm.split() if t and t not in _CLUSTER_STOP_WORDS}


def extract_verdict_polarity(answer_markdown: str) -> str:
    """Classify the leading verdict polarity from the start of answer_markdown."""
    head = str(answer_markdown or "").strip()[:220]
    if not head:
        return "other"
    if _VERDICT_AMBIGUOUS_RE.search(head):
        return "ambiguous"
    if _VERDICT_YES_RE.search(head):
        return "yes"
    if _VERDICT_NO_RE.search(head):
        return "no"
    return "other"


def find_near_duplicate_clusters(rows: list[dict]) -> list[dict]:
    """Cluster near-duplicate uncached questions and flag confidence or verdict conflicts."""
    candidates = [r for r in rows if not r.get("cached") and str(r.get("query") or "").strip()]
    n = len(candidates)
    if n < 2:
        return []

    norms = [state.normalize_question_for_cache(r["query"]) for r in candidates]
    tok_sets = [_content_tokens(r["query"]) for r in candidates]

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        for j in range(i + 1, n):
            # Answers from before and after an update are expected to differ
            if str(candidates[i].get("corpus_version") or "") != str(candidates[j].get("corpus_version") or ""):
                continue
            if norms[i] and norms[i] == norms[j]:
                union(i, j)
                continue
            ta, tb = tok_sets[i], tok_sets[j]
            if not ta or not tb:
                continue
            shared = len(ta & tb)
            if shared < 2:
                continue
            jaccard = shared / float(len(ta | tb))
            if jaccard >= 0.45:
                union(i, j)

    groups: dict[int, list[dict]] = {}
    for idx, row in enumerate(candidates):
        groups.setdefault(find(idx), []).append(row)

    clusters: list[dict] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: str(r.get("ts") or ""))
        confs = sorted({str(r.get("confidence") or "").strip().lower() for r in members if str(r.get("confidence") or "").strip()})
        polarities = {extract_verdict_polarity(r.get("answer_markdown") or "") for r in members}
        reasons: list[str] = []
        if len(confs) >= 2:
            reasons.append(f"confidence mismatch ({', '.join(confs)})")
        if "yes" in polarities and "no" in polarities:
            reasons.append("conflicting yes/no leading verdicts")
        clusters.append({
            "inconsistent": bool(reasons),
            "reasons": reasons,
            "confidences": confs,
            "polarities": sorted(polarities),
            "questions": [
                {
                    "ts": str(m.get("ts") or ""),
                    "query": str(m.get("query") or ""),
                    "confidence": str(m.get("confidence") or ""),
                    "polarity": extract_verdict_polarity(m.get("answer_markdown") or ""),
                    "cost_usd": float(m.get("cost_usd") or 0.0),
                    "used_web_search": bool(m.get("used_web_search")),
                }
                for m in members
            ],
        })

    clusters.sort(key=lambda c: (not c["inconsistent"], -len(c["questions"])))
    return clusters


def inspect_answer(row: dict, conn=None) -> list[dict]:
    """Run zero-cost deterministic QA checks on a single logged query/answer row."""
    findings: list[dict] = []
    cached = bool(row.get("cached"))
    ans = str(row.get("answer_markdown") or "")
    ans_low = ans.lower()
    conf = str(row.get("confidence") or "").strip().lower()
    reason = str(row.get("uncertainty_reason") or "")
    cost = float(row.get("cost_usd") or 0.0)
    q = str(row.get("query") or "").strip()
    scope = "homebrew" if row.get("scope") == "homebrew" else "official"

    if row.get("feedback") == "down" or int(row.get("feedback_down") or 0) > 0:
        down_n = int(row.get("feedback_down") or 0)
        detail = f"Received {down_n} downvote(s)" if down_n else "Received thumbs-down feedback"
        findings.append({"severity": "high", "category": "accuracy", "code": "downvoted", "detail": detail})

    if "not structured json" in reason.lower():
        findings.append({
            "severity": "high",
            "category": "system",
            "code": "phase1_json_fallback",
            "detail": "Phase 1 returned non-JSON output and triggered fallback web search",
        })

    if not cached and not ans.strip():
        findings.append({
            "severity": "high",
            "category": "system",
            "code": "missing_answer",
            "detail": "Uncached query row has empty answer_markdown",
        })

    for ws in (row.get("web_sources") or []):
        if isinstance(ws, dict):
            title = str(ws.get("title") or "")
            url = str(ws.get("url") or "")
            if bot._is_excluded_web_source(title, url):
                findings.append({
                    "severity": "high",
                    "category": "accuracy",
                    "code": "excluded_web_source",
                    "detail": f"Excluded web source leaked into web_sources: {title or url}",
                })
                break

    if _STRAY_TAG_RE.search(ans):
        findings.append({
            "severity": "high",
            "category": "legibility",
            "code": "stray_internal_tags",
            "detail": "Stray <confidence> or <discord_summary> tag left inside answer_markdown",
        })

    if not cached and cost > 0.10:
        findings.append({
            "severity": "medium",
            "category": "system",
            "code": "high_cost_outlier",
            "detail": f"Uncached query cost ${cost:.4f} (over $0.10 threshold)",
        })

    if ans.strip() and conf in ("medium", "low"):
        if not any(marker in ans_low for marker in _AMBIGUOUS_MARKERS):
            findings.append({
                "severity": "medium",
                "category": "legibility",
                "code": "ambiguous_missing_both_sides",
                "detail": f"Confidence is '{conf}' but answer lacks markers for competing interpretations",
            })

    if ans.strip() and _TIRULES_PROOF_RE.search(ans):
        findings.append({
            "severity": "medium",
            "category": "accuracy",
            "code": "tirules_cited_as_proof",
            "detail": "Answer appears to cite tirules2.com/tirules.com as proof instead of reference-only",
        })

    if ans.strip():
        # List items, quotes and headings are separate blocks even without a blank line between them
        paragraphs = [p.strip() for p in _BLOCK_SPLIT_RE.split(ans) if p.strip()]
        has_structure = bool(_MD_STRUCTURE_RE.search(ans))
        max_para = max((len(p) for p in paragraphs), default=0)
        if (len(ans) > 1200 and not has_structure) or max_para > 900:
            findings.append({
                "severity": "low",
                "category": "legibility",
                "code": "wall_of_text",
                "detail": f"Long unstructured block (len={len(ans)}, max_paragraph={max_para})",
            })
        if len(ans) > 5000:
            findings.append({
                "severity": "low",
                "category": "legibility",
                "code": "excessive_length",
                "detail": f"Answer is {len(ans):,} chars (> 5,000)",
            })

    if conn is not None and not cached and q:
        try:
            p_hits = retrieval.search_primary(conn, q, scope=scope, limit=8, expand_synonyms=True)
            c_hits = retrieval.lookup_cards(conn, q, scope=scope, limit=6)
            if not p_hits and not c_hits:
                findings.append({
                    "severity": "low",
                    "category": "system",
                    "code": "retrieval_miss_candidate",
                    "detail": "Turn-0 retrieval returned 0 primary sources and 0 cards",
                })
            elif row.get("used_web_search") and not p_hits:
                findings.append({
                    "severity": "low",
                    "category": "system",
                    "code": "retrieval_miss_candidate",
                    "detail": "Phase 2 ran while Turn-0 primary retrieval returned 0 rows",
                })
        except Exception:
            pass

    return findings


def run_deterministic_audit(rows: list[dict], conn=None) -> dict:
    """Run all deterministic checks and compute summary metrics."""
    total = len(rows)
    cached_cnt = sum(1 for r in rows if r.get("cached"))
    uncached = [r for r in rows if not r.get("cached")]
    uncached_cnt = len(uncached)
    total_cost = sum(float(r.get("cost_usd") or 0.0) for r in rows)
    avg_uncached_cost = (
        sum(float(r.get("cost_usd") or 0.0) for r in uncached) / uncached_cnt
        if uncached_cnt
        else 0.0
    )

    conf_counts = {"high": 0, "medium": 0, "low": 0, "other": 0}
    for r in uncached:
        c = str(r.get("confidence") or "").strip().lower()
        if c in ("high", "medium", "low"):
            conf_counts[c] += 1
        else:
            conf_counts["other"] += 1

    up_cnt = sum(1 for r in rows if r.get("feedback") == "up" or int(r.get("feedback_up") or 0) > 0)
    down_cnt = sum(1 for r in rows if r.get("feedback") == "down" or int(r.get("feedback_down") or 0) > 0)

    findings_by_row: dict[int, list[dict]] = {}
    findings_by_code: dict[str, int] = {}
    flagged_rows: list[dict] = []

    for idx, row in enumerate(rows):
        row_findings = inspect_answer(row, conn=conn)
        if row_findings:
            findings_by_row[idx] = row_findings
            for f in row_findings:
                findings_by_code[f["code"]] = findings_by_code.get(f["code"], 0) + 1
            flagged_rows.append({
                "idx": idx,
                "ts": str(row.get("ts") or ""),
                "query": str(row.get("query") or ""),
                "confidence": str(row.get("confidence") or ""),
                "cost_usd": float(row.get("cost_usd") or 0.0),
                "source": str(row.get("source") or "web"),
                "findings": row_findings,
            })

    flagged_rows.sort(
        key=lambda item: (
            min(_SEVERITY_RANK.get(f["severity"], 9) for f in item["findings"]),
            -len(item["findings"]),
            item["ts"],
        )
    )

    clusters = find_near_duplicate_clusters(rows)
    inconsistent_clusters = [c for c in clusters if c["inconsistent"]]

    return {
        "summary": {
            "total": total,
            "uncached": uncached_cnt,
            "cached": cached_cnt,
            "cache_rate_pct": round((cached_cnt / total * 100.0), 1) if total else 0.0,
            "web_count": sum(1 for r in rows if r.get("source") != "discord"),
            "discord_count": sum(1 for r in rows if r.get("source") == "discord"),
            "phase2_count": sum(1 for r in uncached if r.get("used_web_search")),
            "confidence_counts": conf_counts,
            "total_cost_usd": round(total_cost, 4),
            "avg_uncached_cost_usd": round(avg_uncached_cost, 4),
            "upvotes": up_cnt,
            "downvotes": down_cnt,
            "flagged_count": len(flagged_rows),
            "inconsistent_cluster_count": len(inconsistent_clusters),
        },
        "findings_by_row": findings_by_row,
        "findings_by_code": dict(sorted(findings_by_code.items(), key=lambda kv: (-kv[1], kv[0]))),
        "flagged_rows": flagged_rows,
        "clusters": clusters,
        "inconsistent_clusters": inconsistent_clusters,
    }


def select_sample_for_ai(rows: list[dict], det_audit: dict, max_sample: int = 20) -> list[dict]:
    """Select up to `max_sample` uncached answered rows prioritized by risk + even recency."""
    cap = max(0, int(max_sample))
    if cap == 0:
        return []

    inconsistent_queries = {
        (q_item["ts"], q_item["query"])
        for c in det_audit.get("inconsistent_clusters", [])
        for q_item in c.get("questions", [])
    }
    findings_by_row = det_audit.get("findings_by_row", {})

    scored: list[tuple[int, int, dict]] = []
    for idx, row in enumerate(rows):
        if row.get("cached") or not str(row.get("answer_markdown") or "").strip():
            continue
        score = 0
        row_findings = findings_by_row.get(idx, [])
        severities = {f["severity"] for f in row_findings}
        if row.get("feedback") == "down" or int(row.get("feedback_down") or 0) > 0:
            score += 100
        if (str(row.get("ts") or ""), str(row.get("query") or "")) in inconsistent_queries:
            score += 60
        if "high" in severities:
            score += 50
        if str(row.get("confidence") or "").strip().lower() in ("low", "medium"):
            score += 25
        if "medium" in severities:
            score += 15
        if "low" in severities:
            score += 5
        scored.append((score, idx, row))

    if len(scored) <= cap:
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [t[2] for t in scored]

    # Pick high-priority rows first, then fill remaining slots evenly across the rest
    priority = [t for t in scored if t[0] > 0]
    priority.sort(key=lambda t: (-t[0], t[1]))
    chosen = priority[:cap]
    chosen_idxs = {t[1] for t in chosen}

    remaining = [t for t in scored if t[1] not in chosen_idxs]
    slots = cap - len(chosen)
    if slots > 0 and remaining:
        remaining.sort(key=lambda t: t[1])  # row order (most recent first from fetch_logs)
        step = len(remaining) / float(slots)
        for s_i in range(slots):
            pick = remaining[min(len(remaining) - 1, int(s_i * step))]
            if pick[1] not in chosen_idxs:
                chosen.append(pick)
                chosen_idxs.add(pick[1])

    return [t[2] for t in chosen]


def _build_judge_item_payload(item_id: str, row: dict, findings: list[dict], conn) -> dict:
    q = str(row.get("query") or "")
    scope = "homebrew" if row.get("scope") == "homebrew" else "official"
    cards_ctx: list[dict] = []
    primary_ctx: list[dict] = []
    if conn is not None and q:
        try:
            for c in retrieval.lookup_cards(conn, q, scope=scope, limit=2):
                cards_ctx.append({"title": c["title"], "section": c["section"], "text": c["content"][:400]})
            for p in retrieval.search_primary(conn, q, scope=scope, limit=2, expand_synonyms=True):
                primary_ctx.append({"source_id": p["source_id"], "title": p["title"], "text": p["content"][:450]})
        except Exception:
            pass
    return {
        "id": item_id,
        "ts": str(row.get("ts") or ""),
        "source": str(row.get("source") or "web"),
        "scope": scope,
        "question": q,
        "confidence": str(row.get("confidence") or ""),
        "used_web_search": bool(row.get("used_web_search")),
        "cost_usd": float(row.get("cost_usd") or 0.0),
        "feedback": view_logs._format_vote(row),
        "deterministic_flags": [f["code"] for f in findings],
        "answer_excerpt": str(row.get("answer_markdown") or "")[:2200],
        "ground_truth_cards": cards_ctx,
        "ground_truth_primary": primary_ctx,
    }


def run_ai_judge(
    sample_rows: list[dict],
    det_audit: dict,
    conn,
    api_key: str,
    *,
    model: str = bot.DEFAULT_MODEL,
    thinking_level: str = "high",
    batch_size: int = 10,
) -> dict:
    """Batch-review sampled Q&As with Gemini against official corpus excerpts."""
    if not sample_rows or not str(api_key or "").strip():
        return {}

    eff_batch = max(1, min(int(batch_size or 10), 10))
    usage = bot._empty_usage()
    batch_summaries: list[str] = []
    score_totals = {"accuracy": 0.0, "consistency": 0.0, "legibility": 0.0}
    score_weights = 0.0
    flagged_answers: list[dict] = []
    improvements_by_title: dict[str, dict] = {}
    regression_tests: list[dict] = []
    seen_test_qs: set[str] = set()

    # Map (ts, query) -> findings list for quick lookup
    row_findings_lookup: dict[tuple[str, str], list[dict]] = {}
    for fr in det_audit.get("flagged_rows", []):
        row_findings_lookup[(fr["ts"], fr["query"])] = fr["findings"]

    for start in range(0, len(sample_rows), eff_batch):
        batch = sample_rows[start : start + eff_batch]
        items = [
            _build_judge_item_payload(
                f"Q{start + offset + 1}",
                r,
                row_findings_lookup.get((str(r.get("ts") or ""), str(r.get("query") or "")), []),
                conn,
            )
            for offset, r in enumerate(batch)
        ]
        user_text = (
            "Review the following Jol-Nar Rules Bot Q&A records (batch "
            f"{start // eff_batch + 1}) and return JSON per your instructions.\n\n"
            + json.dumps(items, ensure_ascii=False, indent=2)
        )
        payload = {
            "system_instruction": {"parts": [{"text": _JUDGE_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingLevel": thinking_level},
            },
        }
        try:
            resp = bot.call_gemini(api_key, model, payload, timeout=120)
            bot._add_usage(usage, resp)
            cands = resp.get("candidates") or []
            raw = bot._extract_text_parts(cands[0]) if cands else ""
            parsed = bot._parse_json_lenient(raw)
        except Exception as e:
            sys.stderr.write(f"[jolnar-audit] AI judge batch failed: {e}\n")
            parsed = None

        if not isinstance(parsed, dict):
            continue

        es = str(parsed.get("executive_summary") or "").strip()
        if es:
            batch_summaries.append(es)

        sc = parsed.get("scores") or {}
        if isinstance(sc, dict):
            w = float(len(batch))
            has_any = False
            for k in ("accuracy", "consistency", "legibility"):
                val = sc.get(k)
                if isinstance(val, (int, float)):
                    score_totals[k] += float(val) * w
                    has_any = True
            if has_any:
                score_weights += w

        id_to_query = {it["id"]: it["question"] for it in items}
        for fa in (parsed.get("flagged_answers") or []):
            if isinstance(fa, dict) and fa.get("issue"):
                fid = str(fa.get("id") or "")
                flagged_answers.append({
                    "id": fid,
                    "question": id_to_query.get(fid, ""),
                    "issue": str(fa.get("issue") or "").strip(),
                    "suggested_fix": str(fa.get("suggested_fix") or "").strip(),
                })

        for imp in (parsed.get("system_improvements") or []):
            if not isinstance(imp, dict):
                continue
            title = str(imp.get("title") or "").strip()
            if not title:
                continue
            key = title.lower()
            prio = str(imp.get("priority") or "P2").upper()
            if prio not in _PRIORITY_RANK:
                prio = "P2"
            entry = {
                "priority": prio,
                "area": str(imp.get("area") or "prompt").strip(),
                "target_file": str(imp.get("target_file") or "").strip(),
                "title": title,
                "recommendation": str(imp.get("recommendation") or "").strip(),
                "evidence": str(imp.get("evidence") or "").strip(),
            }
            if key not in improvements_by_title or _PRIORITY_RANK[prio] < _PRIORITY_RANK[improvements_by_title[key]["priority"]]:
                improvements_by_title[key] = entry

        for rt in (parsed.get("proposed_regression_tests") or []):
            if not isinstance(rt, dict):
                continue
            rq = str(rt.get("question") or "").strip()
            if not rq or rq.lower() in seen_test_qs or len(regression_tests) >= 5:
                continue
            seen_test_qs.add(rq.lower())
            regression_tests.append({
                "question": rq,
                "expected_confidence": str(rt.get("expected_confidence") or "medium").lower(),
                "expected_behavior": str(rt.get("expected_behavior") or "").strip(),
            })

    scores = (
        {k: round(score_totals[k] / score_weights, 1) for k in ("accuracy", "consistency", "legibility")}
        if score_weights > 0
        else {}
    )
    improvements = sorted(
        improvements_by_title.values(),
        key=lambda imp: (_PRIORITY_RANK.get(imp["priority"], 9), imp["title"].lower()),
    )
    return {
        "model": model,
        "sampled_count": len(sample_rows),
        "executive_summary": " ".join(batch_summaries).strip(),
        "scores": scores,
        "flagged_answers": flagged_answers,
        "system_improvements": improvements,
        "proposed_regression_tests": regression_tests,
        "usage": usage,
        "cost": bot.estimate_cost(usage),
    }


def run_consistency_canaries(
    db_path: str,
    api_key: str,
    brave_key: str = "",
    bgg_token: str = "",
) -> list[dict]:
    """Run fixed 2-phrasing consistency canary pairs live against bot.ask()."""
    results: list[dict] = []
    for pair in CONSISTENCY_CANARIES:
        runs: list[dict] = []
        for q in pair["questions"]:
            res = bot.ask(
                q,
                scope="official",
                db_path=db_path,
                api_key=api_key,
                brave_api_key=brave_key,
                bgg_token=bgg_token,
                thinking_level="medium",
            )
            runs.append({
                "question": q,
                "confidence": res["confidence"],
                "used_web_search": bool(res["used_web_search"]),
                "elapsed_s": res["elapsed_s"],
                "cost_usd": float((res.get("cost") or {}).get("total_cost_post_free_usd") or 0.0),
                "polarity": extract_verdict_polarity(res.get("answer_markdown") or ""),
            })
        confs = {r["confidence"] for r in runs}
        webs = {r["used_web_search"] for r in runs}
        conf_match = len(confs) == 1 and pair["expected_confidence"] in confs
        web_match = len(webs) == 1 and pair["expected_web_search"] in webs
        status = "pass" if (conf_match and web_match) else "warn"
        results.append({
            "name": pair["name"],
            "expected_confidence": pair["expected_confidence"],
            "expected_web_search": pair["expected_web_search"],
            "status": status,
            "conf_match": conf_match,
            "web_match": web_match,
            "runs": runs,
        })
    return results


def render_markdown_report(
    det_audit: dict,
    ai_report: dict | None = None,
    canaries: list[dict] | None = None,
    *,
    days: int = 7,
) -> str:
    """Render the audit results into a structured GitHub Issue Markdown report."""
    s = det_audit["summary"]
    cc = s["confidence_counts"]
    lines: list[str] = [
        f"## Jol-Nar QA Audit (last {days} day{'s' if days != 1 else ''})",
        "",
        "### Summary Metrics",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Logged queries | {s['total']} ({s['uncached']} uncached, {s['cached']} cached / {s['cache_rate_pct']}%) |",
        f"| Channels | {s['web_count']} web, {s['discord_count']} Discord |",
        f"| Phase 2 web/BGG lookups | {s['phase2_count']} of {s['uncached']} uncached |",
        f"| Confidence (uncached) | high: {cc['high']}, medium: {cc['medium']}, low: {cc['low']}, other: {cc['other']} |",
        f"| Query spend | ${s['total_cost_usd']:.4f} total (${s['avg_uncached_cost_usd']:.4f} avg/uncached) |",
        f"| User feedback | {s['upvotes']} up / {s['downvotes']} down |",
        f"| Deterministic flags | {s['flagged_count']} flagged row(s), {s['inconsistent_cluster_count']} inconsistent cluster(s) |",
    ]
    if ai_report and ai_report.get("cost"):
        ai_cost = float(ai_report["cost"].get("total_cost_post_free_usd") or 0.0)
        lines.append(f"| Audit AI judge spend | ${ai_cost:.4f} ({ai_report.get('sampled_count', 0)} sampled Q&As) |")

    if ai_report:
        lines.extend(["", "### Executive Summary & Quality Scores", ""])
        if ai_report.get("scores"):
            sc = ai_report["scores"]
            lines.append(
                f"**Accuracy:** {sc.get('accuracy', '-')}/5 | "
                f"**Consistency:** {sc.get('consistency', '-')}/5 | "
                f"**Legibility:** {sc.get('legibility', '-')}/5"
            )
            lines.append("")
        if ai_report.get("executive_summary"):
            lines.append(ai_report["executive_summary"])
        else:
            lines.append("_(No AI summary returned.)_")

        improvements = ai_report.get("system_improvements") or []
        if improvements:
            lines.extend(["", "### Prioritized System Improvement Suggestions", ""])
            for imp in improvements:
                target = f" (`{imp['target_file']}`)" if imp.get("target_file") else ""
                lines.append(f"- **[{imp['priority']}] {imp['title']}** — *{imp['area']}*{target}")
                if imp.get("recommendation"):
                    lines.append(f"  - Fix: {imp['recommendation']}")
                if imp.get("evidence"):
                    lines.append(f"  - Evidence: {imp['evidence']}")

    inconsistent = det_audit.get("inconsistent_clusters") or []
    lines.extend(["", "### Consistency Alerts", ""])
    if inconsistent:
        for i, c in enumerate(inconsistent, 1):
            lines.append(f"#### Cluster {i}: {'; '.join(c['reasons'])}")
            for q_item in c["questions"]:
                lines.append(
                    f"- `{q_item['ts']}` [{q_item['confidence'] or '?'} / {q_item['polarity']}] "
                    f"(${q_item['cost_usd']:.4f}) — {q_item['query']}"
                )
            lines.append("")
    else:
        lines.append("No inconsistent near-duplicate question clusters detected in this window.")

    lines.extend(["", "### Deterministic Health & Legibility Findings", ""])
    by_code = det_audit.get("findings_by_code") or {}
    if by_code:
        lines.extend(["| Finding code | Count |", "| --- | ---: |"])
        for code, cnt in by_code.items():
            lines.append(f"| `{code}` | {cnt} |")
        lines.extend(["", "**Top flagged queries:**", ""])
        for fr in (det_audit.get("flagged_rows") or [])[:12]:
            codes = ", ".join(f"`{f['code']}`" for f in fr["findings"])
            lines.append(
                f"- `{fr['ts']}` ({fr['source']}, {fr['confidence'] or '?'}, ${fr['cost_usd']:.4f}) — "
                f"{fr['query']} — {codes}"
            )
    else:
        lines.append("No deterministic issues flagged in this window.")

    if ai_report and ai_report.get("flagged_answers"):
        lines.extend(["", "### AI-Flagged Answers", ""])
        for fa in ai_report["flagged_answers"]:
            label = f"**{fa['id']}**" + (f" — {fa['question']}" if fa.get("question") else "")
            lines.append(f"- {label}")
            lines.append(f"  - Issue: {fa['issue']}")
            if fa.get("suggested_fix"):
                lines.append(f"  - Suggested fix: {fa['suggested_fix']}")

    if canaries:
        lines.extend([
            "",
            "### Live Consistency Canaries",
            "",
            "| Pair | Status | Expected | Run A | Run B | Cost |",
            "| --- | --- | --- | --- | --- | ---: |",
        ])
        for pair in canaries:
            icon = "PASS" if pair["status"] == "pass" else "WARN"
            exp = f"{pair['expected_confidence']} / web={pair['expected_web_search']}"
            r0, r1 = pair["runs"][0], pair["runs"][1]
            c_tot = r0["cost_usd"] + r1["cost_usd"]
            lines.append(
                f"| {pair['name']} | **{icon}** | `{exp}` | "
                f"`{r0['confidence']}` / web={r0['used_web_search']} ({r0['elapsed_s']}s) | "
                f"`{r1['confidence']}` / web={r1['used_web_search']} ({r1['elapsed_s']}s) | "
                f"${c_tot:.4f} |"
            )

    if ai_report and ai_report.get("proposed_regression_tests"):
        lines.extend(["", "### Proposed Regression Tests", ""])
        for rt in ai_report["proposed_regression_tests"]:
            lines.append(
                f"- `{rt['question']}` → expected `{rt['expected_confidence']}`: {rt['expected_behavior']}"
            )

    text = "\n".join(lines).strip() + "\n"
    if len(text) > MAX_REPORT_CHARS:
        text = text[: MAX_REPORT_CHARS - 80].rstrip() + "\n\n_(Report truncated to fit GitHub Issue limit.)_\n"
    return text


def _resolve_secret(env_var: str, param_name: str, region: str = "us-east-1") -> str:
    val = os.environ.get(env_var, "").strip()
    if val and val != "UNCONFIGURED":
        return val
    try:
        import boto3  # type: ignore

        ssm = boto3.client("ssm", region_name=region)
        resp = ssm.get_parameter(Name=param_name, WithDecryption=True)
        v = ((resp.get("Parameter") or {}).get("Value") or "").strip()
        if v and v != "UNCONFIGURED":
            return v
    except Exception:
        pass
    aws_bin = shutil.which("aws")
    if aws_bin:
        try:
            proc = subprocess.run(
                [
                    aws_bin, "ssm", "get-parameter",
                    "--name", param_name,
                    "--with-decryption",
                    "--region", region,
                    "--query", "Parameter.Value",
                    "--output", "text",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0:
                v = (proc.stdout or "").strip()
                if v and v != "UNCONFIGURED":
                    return v
        except Exception:
            pass
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="Audit recent Jol-Nar Rules Bot questions and answers.")
    ap.add_argument("--days", type=int, default=7, help="Look back N days (0 = all logged rows)")
    ap.add_argument("--max-sample", type=int, default=20, help="Max Q&As to send to AI judge")
    ap.add_argument("--db", default=retrieval.DEFAULT_DB, help="Path to corpus.sqlite")
    ap.add_argument("--table", default="tirules-jolnar-state", help="DynamoDB state table name")
    ap.add_argument("--region", default="us-east-1", help="AWS region")
    ap.add_argument("--model", default=bot.DEFAULT_MODEL, help="Gemini model ID for AI judge")
    ap.add_argument("--thinking-level", default="high", choices=["minimal", "low", "medium", "high"], help="Reasoning level for AI judge")
    ap.add_argument("--report", default="", help="Optional path to write Markdown report")
    ap.add_argument("--run-canaries", action="store_true", help="Also run live consistency canary pairs")
    ap.add_argument("--no-ai", action="store_true", help="Skip AI judge pass (deterministic checks only)")
    ap.add_argument("--json", action="store_true", help="Print JSON output instead of Markdown")
    ap.add_argument("--skip-if-empty", action="store_true", help="Write empty report if 0 queries and no canaries")
    args = ap.parse_args()

    all_rows = view_logs.fetch_logs(args.table, args.region, include_answers=True)
    rows = filter_rows_by_days(all_rows, args.days)

    if not rows and not args.run_canaries and args.skip_if_empty:
        if args.report:
            with open(args.report, "w", encoding="utf-8") as f:
                f.write("")
        if args.json:
            print(json.dumps({"days": args.days, "skipped": True, "total": 0}))
        else:
            print(f"No queries logged in the last {args.days} day(s); skipping report.")
        return 0

    conn = retrieval.open_db(args.db) if (args.db and os.path.exists(args.db)) else None
    try:
        det_audit = run_deterministic_audit(rows, conn=conn)
        ai_report = None
        canaries = None

        need_gemini = (not args.no_ai and det_audit["summary"]["uncached"] > 0) or args.run_canaries
        gemini_key = _resolve_secret("GEMINI_API_KEY", GEMINI_KEY_PARAM, region=args.region) if need_gemini else ""

        if not args.no_ai and det_audit["summary"]["uncached"] > 0:
            if not gemini_key:
                sys.stderr.write("[jolnar-audit] GEMINI_API_KEY unavailable; skipping AI judge pass\n")
            else:
                sample = select_sample_for_ai(rows, det_audit, max_sample=args.max_sample)
                ai_report = run_ai_judge(
                    sample,
                    det_audit,
                    conn,
                    gemini_key,
                    model=args.model,
                    thinking_level=args.thinking_level,
                )

        if args.run_canaries:
            if not gemini_key:
                sys.stderr.write("[jolnar-audit] GEMINI_API_KEY unavailable; skipping live canaries\n")
            else:
                brave_key = _resolve_secret("BRAVE_API_KEY", BRAVE_KEY_PARAM, region=args.region)
                bgg_tok = _resolve_secret("BGG_API_TOKEN", BGG_TOKEN_PARAM, region=args.region)
                canaries = run_consistency_canaries(args.db, gemini_key, brave_key=brave_key, bgg_token=bgg_tok)
    finally:
        if conn is not None:
            conn.close()

    md_report = render_markdown_report(det_audit, ai_report=ai_report, canaries=canaries, days=args.days)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(md_report)

    if args.json:
        print(json.dumps({
            "days": args.days,
            "deterministic": {
                k: v for k, v in det_audit.items() if k != "findings_by_row"
            },
            "ai_report": ai_report,
            "canaries": canaries,
        }, ensure_ascii=False, indent=2))
    else:
        print(md_report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

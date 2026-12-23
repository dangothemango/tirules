#!/usr/bin/env python3
"""Jol-Nar Rules Bot — two-phase TI4 rules agent powered by Gemini Helium.

Pure Python stdlib (no third-party packages) so the core engine can move straight to AWS Lambda.

Pipeline:
  1. Initial deterministic hybrid FTS5 retrieval over:
       - Primary sources 1-15 (proof)
       - Normalized official card/component text (proof)
       - tirules2.com notes (reference only — NEVER used as proof)
       - (Homebrew mode only) Discordant Stars cards & homebrew.tirules2.com notes
  2. Phase 1: Gemini Helium with custom local-corpus tool calls (NO google_search attached).
     Produces a structured answer + confidence assessment.
  3. Phase 2 (ONLY if Phase 1 is uncertain or needs web lookup): Fresh Gemini Helium call
     with Google Search grounding to check missing card wordings, community rulings, and
     official updates.

Usage:
    python3 tools/jolnar/bot.py "Can PDS shoot through an entropic scar?"
    python3 tools/jolnar/bot.py "How does X work?" --homebrew
    python3 tools/jolnar/bot.py "How does X work?" --dry-run --verbose
    python3 tools/jolnar/bot.py "How does X work?" --json --thinking-level medium
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Allow importing local helpers whether invoked as script or module
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import forum_search
import retrieval

DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-helium")
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
MAX_PROOF_PASSAGES = 5  # full source passages added through the site notes' proofs
DISCORD_SUMMARY_MAX_CHARS = 900

# Global Paid Tier pricing estimates for Gemini Helium (USD per 1M tokens)
PRICE_INPUT_PER_1M = 1.50
PRICE_CACHED_PER_1M = 0.075
PRICE_OUTPUT_PER_1M = 7.50
PRICE_SEARCH_QUERY = 0.014  # after 5,000 free search queries/month

SOURCE_AUTHORITY_GUIDE = """Source authority & era hierarchy (highest precedence first):
1. Official newest expansions & errata:
   - Source [7] Thunder's Edge Rulebook (newest official rulebook; overrides older rules where changed)
   - Source [15] Codex 4.5 Technology Card Updates
   - Official Card & Component Text (AsyncTI4 dataset — prefer Thunder's Edge / Codex IV ΩΩ / Codex III / II / I over superseded versions; note AsyncTI4 updates official Codex/errata card text in place even when the expansion label still shows the original expansion like `[Prophecy of Kings]`. Never invent `Ω` or `ΩΩ` suffixes that do not appear on the card title.)
   - Sources [10]–[12], [14] Twilight Codex Vol. I–IV
2. Core official rules:
   - Source [1] Living Rules Reference v2.0 (PoK)
   - Source [8] Prophecy of Kings Rulebook
   - Source [3] Learn to Play
3. Designer rulings (high weight, note dates as newer expansions may supersede):
   - Source [9] Designer Q&A
   - Source [5] Compiled Designer Rulings (2018-2019)
   - Source [4] Unofficially Official FAQ & Errata (PoK v3.1.1): compiles designer rulings. Follow it unless newer official text ([7], [15], current card text) says otherwise. A ruling that rests on it scores 4, not 5.
4. Community consensus & wikis (secondary support, not binding over official text):
   - Source [2] RulesPal TI4 FAQ
   - Source [6] RAW & Community Consensus Rulings
   - Source [13] Thunder's Edge revised strategy cards (TI Wiki)
5. tirules2.com site notes (REFERENCE ONLY — NEVER USE AS PROOF):
   - Never cite a tirules2.com note as the proof or basis for a ruling.
   - If a tirules2.com note directly addresses the question, include its exact URL in tirules_links so the user can jump to it as a helpful reference.
   - If a matching tirules2.com note has citation "*" (no source) and no primary source confirms it, score confidence 3 or lower and set needs_web_search=true."""

CONFIDENCE_LABELS = {
    5: "Official ruling",
    4: "Follows from official rules",
    3: "Community consensus",
    2: "Disputed",
    1: "Unknown",
}

CONFIDENCE_SCALE = """  - `5` Official ruling: official primary text (`[1]`, `[3]`, `[7]`, `[8]`, `[10]`–`[15]`, or official card text) or an explicit designer ruling (`[5]`, `[9]`) directly covers **this exact interaction**.
  - `4` Follows from official rules: nothing rules on the exact combination, but EVERY step is settled by official text you can quote, and only one reading is defensible. A ruling in the Unofficially Official FAQ (`[4]`) that directly covers the step also counts. If any step rests on analogy, on the rules being silent, or on wording that could mean two things, it is NOT a 4.
  - `3` Community consensus: no official answer, but secondary sources (`[2]`, `[6]`) or players broadly agree.
  - `2` Disputed: two or more readings are genuinely defensible.
  - `1` Unknown: sources are silent, needed card or rules text is missing, or only an unsourced `*` `tirules2.com` note mentions it.
  - BEFORE giving a 4 or 5, write the strongest opposing reading you can build from the exact wording, for each part. Check every word the verdict leans on: does the text really say this thing IS that kind of thing, or only treat it like one? Only quoted text that rules the opposing reading out allows a 4 or 5. If you can only call it unlikely, the score is 2.
  - When torn between two scores, give the lower one."""

READINGS_RULE = """Name each reading by its answer and the text it rests on (for example, **Yes, by the card's wording:** and **No, by LRR 58.4:**). Do NOT call a reading prevailing, consensus or strict RAW unless a source you cite shows it. Say which way you lean and why, or that you don't. If there are more than two real readings, give them all; if only one reading is actually defensible and what is missing is just an explicit ruling, say that instead of inventing a weak second reading."""

OPPOSING_RULE = """Opposing readings are shown to the reader as "Counterargument considered", so write each one as one or two plain sentences a player at the table would follow, at its strongest, naming the exact word or phrase it turns on. `ruled_out_by` is the official text (or Unofficially Official FAQ `[4]` ruling) that defeats it: a short exact quote with its card name in **bold** or its LRR number and `[n]` citation. Leave `ruled_out_by` empty if no quoted text defeats it (that part then can't score above 2). Leave a part out if no reasonable player would argue it: never invent a weak one. Don't repeat ruled-out readings in the answer itself, since they are shown below it. Omit `part` if the question has only one."""

SYSTEM_PHASE1 = f"""You are **Jol-Nar Rules Bot**, the Twilight Imperium 4th Edition rules expert for tirules2.com.
Be precise, objective, concise, and faithful to the exact wording of the game.

{SOURCE_AUTHORITY_GUIDE}

CRITICAL RULES:
- Base EVERY ruling claim ONLY on the provided PRIMARY SOURCES ([1]–[15]) and CARD & COMPONENT TEXT (or additional passages fetched via your tools).
- NEVER use a tirules2.com note or homebrew note as proof for a ruling. If a tirules2.com note immediately addresses the question, mention/link it as a helpful site reference in `tirules_links` (using the exact URL provided).
- Pay close attention to card timing words ("when" vs "after", "must" vs "may", "non-fighter ship", "opponent", "controls", "gains control", "exhausts").
- Prefer non-superseded card versions (Thunder's Edge, ΩΩ) over superseded ones (Base, Ω).
- If the question involves multiple interacting rules/cards/abilities you don't yet have in context, call your tools (`search_primary_sources`, `lookup_card_text`, `search_site_notes`, `read_more_context`) BEFORE answering.
- Never guess or invent rulings! Score confidence from 1 to 5 by the EVIDENCE for the ruling, not by how sure you feel:
{CONFIDENCE_SCALE}
  - Scores 4 and 5 need no web search (`needs_web_search: false`). Scores 1 to 3 do (`needs_web_search: true`).
  - If the question has several parts, score each one in `confidence_parts`, so one unsettled part doesn't hide the settled ones.
- Ambiguous verdicts: Whenever `confidence_score` (or a part's score) is 3 or lower, BOTH `answer_markdown` (right in the Verdict) and `discord_summary` MUST present **both competing interpretations** clearly. {READINGS_RULE} When the score is 4 or 5, give the direct single verdict without inventing artificial ambiguity.
- Off-topic / non-TI4 prompts: If the question is clearly off-topic, chitchat, or a joke unrelated to Twilight Imperium 4th Edition (in any language), set `"confidence_score": null`, `"confidence": "high"`, `"needs_web_search": false`, do NOT call any tools, and reply in 1–2 friendly sentences noting you are the TI4 rules bot (skipping rigid rules templates).
- Conciseness & clean prose: Keep answers concise and scannable (short paragraphs, bullets instead of walls of text; most answers need under ~350 words, but complex ones may run longer). Completeness beats brevity and format: NEVER drop or blur a condition, exception, timing step, dissenting ruling or unresolved point to fit a length or a template. Save words by not repeating yourself, not by leaving things out. If the question has several parts, answer each under its own number, and when they differ in certainty, say which parts are settled and which are not. Cite rules only as standard numbered citations (`[1]`–`[15]`), with any rule number in the prose (`LRR 49.5` [1]), never inside the brackets. Cite card text by putting the card's name in **bold**, with no bracket tag (never `[Card Text]`, `[Card: Name]` or `[Official Card Text]`). `{{chunk N}}` labels are only for `read_more_context`: never show or cite them. Never use raw fleet shorthand (like `cv, cr, 2 ff`). Align prose certainty with the score — never write `"Settled"` on a ruling scored 3 or lower, and don't state the score in the prose (it is shown separately).
- Homebrew rule: If HOMEBREW NOTES or DISCORDANT STARS cards are provided, clearly label them as **Unofficial Homebrew (Discordant Stars)**. If none are provided and the user asks about a Discordant Stars faction/component, state that homebrew content is only available on homebrew.tirules2.com and do not fabricate its rules.

Write `opposing_readings` FIRST, before scoring. {OPPOSING_RULE}
`confidence_parts` is `[]` unless the question has several parts.
When you are ready to give your final answer (after any tool calls), respond ONLY with valid JSON matching this schema (no markdown fences):
{{
  "opposing_readings": [{{"part": "1", "reading": "the strongest opposing reading of that part", "ruled_out_by": "exact quote and where it is from, or empty"}}],
  "confidence_score": 1 | 2 | 3 | 4 | 5,
  "confidence_parts": [{{"part": "1", "score": 4}}],
  "needs_web_search": true | false,
  "uncertainty_reason": "string (empty if confidence_score is 4 or 5)",
  "web_search_queries": ["up to 3 focused search queries if needs_web_search is true (exclude tirules2.com, tirules.com, tirules forks, and LRR mirror sites)"],
  "answer_markdown": "Clear, structured Markdown answer with inline source citations like [1] or [7] and exact quotes where decisive. If confidence_score is 3 or lower, include both competing interpretations right in the verdict, named by their answer and the text they rest on. Clearly separate Official Proof from any Unofficial Homebrew content. Do NOT claim tirules2.com notes are proof.",
  "discord_summary": "Scannable Discord summary STRICTLY under 800 characters. If confidence_score is 4 or 5: line 1 is the direct verdict sentence (e.g. '**Yes.** PDS II can fire into an adjacent system [1].'), blank line, then 1-2 short '- ' bullets with key reasoning. If it is 3 or lower: line 1 states the lean and notes no official ruling settles it, blank line, then one short '- ' bullet for EACH real reading, named by its answer and the text it rests on (e.g. '- **Yes, by the card's wording:** ...'). Never leave a reading out to save space: shorten the settled parts first. Simple **bold**/*italic* only; no headings or tables.",
  "cited_sources": [
    {{"source_id": "1", "label": "LRR v2.0 — 63.4 PDS", "quote": "short exact quote"}}
  ],
  "tirules_links": [
    {{"title": "Page / Section", "url": "exact URL from TIRULES2.COM NOTES or HOMEBREW NOTES", "note": "why it directly addresses the question", "citations": "e.g. 1, 7 or *"}}
  ]
}}"""

SYSTEM_PHASE2 = f"""You are **Jol-Nar Rules Bot**, finishing a Twilight Imperium 4th Edition rules lookup with **Google Search grounding** because the local primary sources left an uncertainty.

{SOURCE_AUTHORITY_GUIDE}

CRITICAL RULES:
- Use Google Search to check ONLY genuine external rulings/discussions: official FFG/Asmodee errata/updates, BoardGameGeek (BGG), r/twilightimperium, RulesPal, TI4 Wiki, and verified Dane Beltrami / Space Cats Peace Turtles (SCPT) / TI4 Discord rulings for the exact unresolved gap.
- If a `BOARDGAMEGEEK FORUM THREADS RETRIEVED` section is provided below, weigh those post excerpts carefully as BGG community discussion (or verified designer ruling ONLY when tagged `[DESIGNER]`), cross-check their dates, and never let an older forum post override newer official proof such as Source `[7]` (Thunder's Edge) or `[15]` (Codex 4.5).
- NEVER search, quote, cite, or list `tirules2.com` (including `homebrew.tirules2.com` or `lite.tirules2.com`), `tirules.com`, any direct fork or mirror of `tirules` (e.g. GitHub/Pages/Vercel/Netlify forks like `bradleysigma/tirules`, `yjmrobert/tirules`, `ti4rules`), or any third-party site that merely reposts, mirrors, or quotes the Living Rules Reference (LRR) or rulebooks (Scribd, AnyFlip, etc. — we already have the official rulebooks locally as Sources `[1]`–`[15]`). Completely ignore any result from those sites (relevant `tirules2.com` notes are already provided separately as reference-only links and are never proof).
- Begin your response with `<opposing>[{{"part": "1", "reading": "...", "ruled_out_by": "..."}}]</opposing>`: a JSON list of the strongest opposing reading of each part (`[]` if there are none). {OPPOSING_RULE}
- Then write `<confidence>N</confidence>` on its own line, where N is 1 to 5, scored by the EVIDENCE for the ruling, not by how sure you feel:
{CONFIDENCE_SCALE}
  - Analogizing an older designer ruling from a *different* component (such as applying a PoK hero Q&A to a new Thunder's Edge breakthrough) is never a 5, and is a 2 when the strict RAW of another rule is in tension with it.
  - If the question has several parts, score each: `<confidence parts="1:2, 2:4, 3:4">2</confidence>`, with the lowest part score as N.
- Immediately follow `<confidence>` with a `<discord_summary>...</discord_summary>` block (STRICTLY under 800 characters; do NOT repeat the confidence label since `<confidence>` already sets it; simple **bold**/*italic* only, no headings or tables):
  - If `<confidence>` is 4 or 5: line 1 is the direct verdict sentence, blank line, then 1-3 short `- ` bullets with the core reasoning (do not force a fake second interpretation).
  - If `<confidence>` is 3 or lower: line 1 states the lean, or that it is unresolved, and that no official ruling settles it, blank line, then one short `- ` bullet for EACH real reading (**both competing interpretations**, or more), named as described below. Never leave a reading out to save space: shorten the settled parts first.
- Follow `<discord_summary>` with a concise, scannable Markdown answer: usually 250–450 words, longer when the question needs it. Use short paragraphs and bullets instead of walls of text. Completeness beats brevity and format: NEVER drop or blur a condition, exception, timing step, dissenting ruling or unresolved point to fit a length or a template. Save words by not repeating yourself, not by leaving things out. State each rule, quote and conclusion once rather than restating it in a later section. Use these sections by default, and adapt, merge or skip them when another structure (such as a timing sequence) explains the ruling better:
  1. **Answer & Verdict** (state clearly whether the question is settled by official text, designer ruling, community consensus, or **genuinely unresolved**. Never write `"Settled"` about anything scored 3 or lower, and don't state the score in the prose. For anything scored 3 or lower, state the lean AND give **both** competing interpretations right inside Section 1, never burying or omitting the counter-reading. {READINGS_RULE} For anything scored 4 or 5, give the direct single verdict. If the question has several parts, answer each under its own number, and when they differ in certainty, say which parts are settled and which are not.)
  2. **Deciding Text** (the exact quotes the verdict turns on, from the verified local excerpts below, including any that cut against it. Quote the decisive words; explain them only if Section 1 did not.)
  3. **Web Findings** (what the web adds beyond the local sources, including any ruling or argument that disagrees with the verdict, naming whether each source is official, designer ruling, community consensus, or speculative debate. If it adds nothing, say so in one sentence. Do not invent quotes or links.)
- Do NOT add a section for tirules2.com notes or a list of links: the page shows both separately.
- Cite rules only as standard numbered citations (`[1]`–`[15]`), with any rule number in the prose (`LRR 49.5` [1]), never inside the brackets. Cite card text by putting the card's name in **bold**, with no bracket tag (never `[Card Text]`, `[Card: Name]` or `[Official Card Text]`).
- If the web also has no official ruling, honestly say **"RAW is ambiguous / no official ruling was found"** and lay out the strongest competing interpretations.
- Keep it well-structured, concise, and helpful for players at the table.
- If homebrew content is present, keep it clearly labeled as **Unofficial Homebrew (Discordant Stars)**."""


TOOL_DECLARATIONS = [
    {
        "name": "search_primary_sources",
        "description": "Search official TI4 primary rules sources (1=LRR 2.0, 2=RulesPal FAQ, 3=Learn to Play, 4=UOF FAQ, 5=Compiled Designer Rulings, 6=RAW Consensus, 7=Thunder's Edge Rulebook, 8=PoK Rulebook, 9=Designer Q&A, 10-12,14=Codex I-IV, 13=TE Wiki strategy cards, 15=Codex 4.5). All results are official proof sources.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Targeted rules keywords or quoted phrase"},
                "source_ids": {
                    "type": "ARRAY",
                    "items": {"type": "STRING"},
                    "description": "Optional list of source IDs to restrict search, e.g. ['1', '7']",
                },
                "limit": {"type": "INTEGER", "description": "Max results (default 6, max 12)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "lookup_card_text",
        "description": "Look up exact TI4 card and component text (action cards, agendas, technologies, relics, explores, promissory notes, public/secret objectives, leaders, faction abilities, units, strategy cards, breakthroughs, galactic events, legendary planets).",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Card name or rules phrase inside the card text"},
                "category": {
                    "type": "STRING",
                    "description": "Optional category: abilities, action_cards, agendas, attachments, breakthroughs, explores, factions, galactic_events, leaders, planets, promissory_notes, public_objectives, relics, rules, secret_objectives, strategy_cards, technologies, units",
                },
                "limit": {"type": "INTEGER", "description": "Max results (default 6, max 10)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_site_notes",
        "description": "Search tirules2.com page notes (and homebrew.tirules2.com notes when in homebrew mode). Notes are REFERENCE ONLY — never use them as proof; only link them when they immediately address the question.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {"type": "STRING", "description": "Keywords to match in notes"},
                "limit": {"type": "INTEGER", "description": "Max results (default 6, max 10)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_more_context",
        "description": "Fetch surrounding chunks around a previously returned chunk_id from the same source document to read full context.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "chunk_id": {"type": "INTEGER", "description": "The number N from the {chunk N} label of a chunk already returned"},
                "window": {"type": "INTEGER", "description": "Number of adjacent chunks on each side (default 1, max 2)"},
            },
            "required": ["chunk_id"],
        },
    },
]


def _chunk_handle(row: dict, handles: bool) -> str:
    """Handle the model passes to read_more_context. Deliberately unlike a [n] citation, which it used to copy."""
    return f"{{chunk {row['id']}}} " if handles else ""


def _format_primary_block(rows: list[dict], handles: bool = True) -> str:
    if not rows:
        return "(none matched)"
    parts = []
    for r in rows:
        url_str = f" | URL: {r['url']}" if r.get("url") else ""
        parts.append(
            f"{_chunk_handle(r, handles)}[Source {r['source_id']}: {r['source_name']} | tier={r['authority_rank']} | {r['section']}{url_str}]\n"
            f"Title: {r['title']}\n{r['content']}"
        )
    return "\n\n---\n\n".join(parts)


_FLEET_UNIT_NAMES = {
    "cv": ("Carrier", "Carriers"),
    "dn": ("Dreadnought", "Dreadnoughts"),
    "cr": ("Cruiser", "Cruisers"),
    "dd": ("Destroyer", "Destroyers"),
    "ff": ("Fighter", "Fighters"),
    "ws": ("War Sun", "War Suns"),
    "fs": ("Flagship", "Flagships"),
    "inf": ("Infantry", "Infantry"),
    "sd": ("Space Dock", "Space Docks"),
    "pds": ("PDS", "PDS"),
    "mf": ("Mech", "Mechs"),
}
_FLEET_LINE_RE = re.compile(r"^(Starting fleet:\s*)(.+)$", re.I | re.M)
_FLEET_ITEM_RE = re.compile(r"^\s*(\d*)\s*([a-z]{2,3})(?:\s+[a-z0-9]+)?\s*$", re.I)


def humanize_starting_fleet(text: str) -> str:
    """Expand AsyncTI4 shorthand on `Starting fleet:` lines into readable unit names."""
    def _expand_line(m: re.Match[str]) -> str:
        prefix, raw_list = m.group(1), m.group(2)
        parts: list[str] = []
        for token in raw_list.split(","):
            tok = token.strip()
            if not tok:
                continue
            mt = _FLEET_ITEM_RE.match(tok)
            if not mt:
                return m.group(0)
            cnt = int(mt.group(1)) if mt.group(1) else 1
            code = mt.group(2).lower()
            names = _FLEET_UNIT_NAMES.get(code)
            if not names:
                return m.group(0)
            label = names[0] if cnt == 1 else names[1]
            parts.append(f"{cnt} {label}")
        return prefix + ", ".join(parts) if parts else m.group(0)

    return _FLEET_LINE_RE.sub(_expand_line, str(text or ""))


def _format_cards_block(rows: list[dict], handles: bool = True) -> str:
    if not rows:
        return "(none matched)"
    parts = []
    for r in rows:
        tag = "HOMEBREW CARD (Discordant Stars — Unofficial)" if r["scope"] == "homebrew" else "OFFICIAL CARD TEXT"
        sup = " [SUPERSEDED]" if r.get("removed") else ""
        content = humanize_starting_fleet(r["content"])
        parts.append(f"{_chunk_handle(r, handles)}[{tag}{sup} | {r['section']}]\n{content}")
    return "\n\n---\n\n".join(parts)


def _question_parts(question: str) -> list[str]:
    """Split "(1) ... (2) ..." questions, so each part gets its own search."""
    parts = [p.strip() for p in re.split(r"(?:^|\s)\(?\d{1,2}[).]\s+", question) if len(p.strip()) > 15]
    return parts if len(parts) > 1 else [question]


def _format_proofs_block(found: list[dict], shown_ids: set[int]) -> str:
    """Source quotes reached through site notes. The note itself is left out: only the sources are proof."""
    lines = []
    for f in found:
        for p in f["proofs"]:
            line = f"- [Source {p['source_id']}] {p['text']}"
            if p["chunk_id"] in shown_ids:
                line += " (full passage above)"
            if line not in lines:
                lines.append(line)
    return "\n".join(lines) or "(none matched)"


def _format_notes_block(rows: list[dict], include_label: bool = True) -> str:
    if not rows:
        return "(none matched)"
    parts = []
    for r in rows:
        cit = r.get("citations") or "(uncited)"
        kind_tag = "HOMEBREW NOTE (UNOFFICIAL, *)" if r["kind"] == "homebrew_note" else f"TIRULES2 NOTE (REFERENCE ONLY, cites: {cit})"
        rem = " [REMOVED]" if r.get("removed") else ""
        parts.append(
            f"{_chunk_handle(r, True)}[{kind_tag}{rem}]\n"
            f"Page: {r['title']} — Section: {r['section']}\n"
            f"URL: {r['url']}\n"
            f"Text: {r['content']}"
        )
    return "\n\n---\n\n".join(parts)


_EXCLUDED_WEB_DOMAINS = (
    "tirules2.com",
    "tirules.com",
    "ti4rules.com",
    "ti-rules.com",
    "ti4-rules.com",
    "scribd.com",
    "anyflip.com",
    "pdfcoffee.com",
    "pubhtml5.com",
    "fliphtml5.com",
    "issuu.com",
    "studylib.net",
    "docplayer.net",
    "pdfdrive.com",
    "yumpu.com",
    "calameo.com",
)
_OFFICIAL_RULE_HOSTS = ("fantasyflightgames.com", "asmodee.net")
_EXCLUDED_WEB_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:tirules2?|ti4-?rules|ti-rules)(?:$|[^a-z0-9])",
    re.I,
)
_LRR_REPOST_RE = re.compile(r"\bliving\s+rules\s+reference\b", re.I)
_EXCLUDED_QUERY_FLAGS = (
    "-site:tirules2.com",
    "-site:tirules.com",
    "-site:ti4rules.com",
    "-site:scribd.com",
    "-inurl:tirules",
)


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    h = (host or "").lower().strip(".")
    return any(h == d or h.endswith("." + d) for d in domains)


def _is_excluded_web_source(title: str, uri: str) -> bool:
    """Exclude tirules2/tirules, forks/mirrors, and third-party LRR repost sites from web sources."""
    raw_uri = (uri or "").strip()
    raw_title = (title or "").strip()
    host = (urllib.parse.urlparse(raw_uri).hostname or "").lower() if raw_uri else ""
    title_low = raw_title.lower()

    if host and _host_matches(host, _EXCLUDED_WEB_DOMAINS):
        return True
    if any(
        title_low == d or title_low.endswith("." + d) or f"//{d}" in title_low or f" {d}" in title_low
        for d in _EXCLUDED_WEB_DOMAINS
    ):
        return True
    if _EXCLUDED_WEB_RE.search(raw_title) or _EXCLUDED_WEB_RE.search(raw_uri):
        return True

    is_official_host = (host and _host_matches(host, _OFFICIAL_RULE_HOSTS)) or any(
        d in title_low for d in _OFFICIAL_RULE_HOSTS
    )
    if not is_official_host and _LRR_REPOST_RE.search(raw_title):
        return True
    return False


def _sanitize_web_queries(queries: list[str]) -> list[str]:
    """Append site/url exclusions for tirules, forks, and LRR mirrors to suggested web queries."""
    out = []
    for q in queries:
        s = str(q or "").strip()
        if not s:
            continue
        low = s.lower()
        for flag in _EXCLUDED_QUERY_FLAGS:
            if flag not in low:
                s += " " + flag
                low += " " + flag
        out.append(s)
    return out


def _empty_usage() -> dict:
    return {
        "api_calls": 0,
        "input_tokens": 0,
        "cached_tokens": 0,
        "output_tokens": 0,
        "thoughts_tokens": 0,
        "web_search_queries": 0,
    }


def _add_usage(total: dict, resp_json: dict) -> None:
    total["api_calls"] += 1
    um = resp_json.get("usageMetadata") or {}
    total["input_tokens"] += int(um.get("promptTokenCount") or 0)
    total["cached_tokens"] += int(um.get("cachedContentTokenCount") or 0)
    total["output_tokens"] += int(um.get("candidatesTokenCount") or 0)
    total["thoughts_tokens"] += int(um.get("thoughtsTokenCount") or 0)


def estimate_cost(usage: dict) -> dict:
    uncached_in = max(0, usage["input_tokens"] - usage["cached_tokens"])
    in_cost = (uncached_in / 1_000_000) * PRICE_INPUT_PER_1M
    cache_cost = (usage["cached_tokens"] / 1_000_000) * PRICE_CACHED_PER_1M
    # Gemini API reports thoughtsTokenCount separately in some models; bill both output and thoughts
    out_total = usage["output_tokens"] + usage["thoughts_tokens"]
    out_cost = (out_total / 1_000_000) * PRICE_OUTPUT_PER_1M
    search_cost_post_free = usage["web_search_queries"] * PRICE_SEARCH_QUERY
    return {
        "token_cost_usd": round(in_cost + cache_cost + out_cost, 6),
        "search_cost_post_free_usd": round(search_cost_post_free, 6),
        "total_cost_in_free_search_usd": round(in_cost + cache_cost + out_cost, 6),
        "total_cost_post_free_usd": round(in_cost + cache_cost + out_cost + search_cost_post_free, 6),
    }


def call_gemini(api_key: str, model: str, payload: dict, timeout: int = 90) -> dict:
    url = f"{GEMINI_BASE}/{model}:generateContent"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:1000]
        raise RuntimeError(f"Gemini API HTTP {e.code} ({model}): {detail}") from e


def _extract_text_parts(candidate: dict) -> str:
    parts = (candidate.get("content") or {}).get("parts") or []
    texts = []
    for p in parts:
        # Skip thought summary parts
        if p.get("thought"):
            continue
        if "text" in p:
            texts.append(p["text"])
    return "\n".join(texts).strip()


_DISCORD_SUMMARY_TAG_RE = re.compile(
    r"<discord_summary>\s*(.*?)\s*</discord_summary>",
    flags=re.I | re.S,
)
_SECTION_HEADER_LINE_RE = re.compile(
    r"^(?:\d+\.\s*)?(?:\*\*|__)?(?:answer\s*&\s*verdict|verdict|summary|tl;?dr|primary\s+sources.*|deciding\s+text|web\s+findings.*|relevant\s+tirules.*)(?:\*\*|__)?\s*:?\s*$",
    flags=re.I,
)


def _extract_discord_summary_tag(text: str) -> tuple[str, str]:
    """Extract <discord_summary>...</discord_summary> from text.

    Returns (summary_text, stripped_markdown).
    """
    m = _DISCORD_SUMMARY_TAG_RE.search(text or "")
    if not m:
        return "", (text or "").strip()
    summary = m.group(1).strip()
    stripped = (text[: m.start()] + text[m.end() :]).strip()
    stripped = re.sub(r"\n{3,}", "\n\n", stripped)
    return summary, stripped


_CONFIDENCE_HEADERS = {
    "high": "\U0001f7e2 **High Confidence**",
    "medium": "\U0001f7e1 **Medium Confidence**",
    "low": "\U0001f534 **Low Confidence**",
}
_INLINE_CONF_PREFIX_RE = re.compile(
    r"^(?:[\U0001f7e2\U0001f7e1\U0001f7e0\U0001f534]\s*)?\*\*\s*(?:confidence\s+[1-5][^*\n]*|confidence\s*:\s*(high|medium|low)|(high|medium|low)\s+confidence)\s*\*\*\s*(?:[\u2014\u2013\-:]+\s*)?",
    flags=re.I,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z*\"(\[])")
_ABBREV_END_RE = re.compile(r"(?:\b(?:e\.g|i\.e|vs|etc|cf|no|sec|rule|p|pp|v\d+)\.)$", flags=re.I)


_SCORE_EMOJI = {5: "\U0001f7e2", 4: "\U0001f7e2", 3: "\U0001f7e1", 2: "\U0001f7e0", 1: "\U0001f534"}


def _parse_score(value) -> int | None:
    m = re.fullmatch(r"\s*([1-5])(?:\s*/\s*5)?\s*", str(value if value is not None else ""))
    return int(m.group(1)) if m else None


def _part_name(raw) -> str:
    """Normalize "Part 1", "(1)" and "1." to "1", so scores and counterarguments match up."""
    return re.sub(r"(?i)^\s*part\b|[()\s.:]", "", str(raw or ""))[:12]


def _parse_score_parts(items) -> list[dict]:
    """Keep valid [{"part": "1", "score": 4}] entries, first score per part."""
    parts: dict[str, int] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = _part_name(item.get("part"))
        score = _parse_score(item.get("score"))
        if name and score:
            parts.setdefault(name, score)
    return [{"part": k, "score": v} for k, v in parts.items()]


def _score_fields(score: int | None, parts: list[dict], fallback: str = "") -> dict:
    """Confidence fields of a result.

    `confidence` stays high/medium/low (from the lowest score) for logs, colors, the audit and older shared
    answers. With no usable score, only that legacy value is set and no score is shown.
    """
    scores = [p["score"] for p in parts] if len(parts) > 1 else ([score] if score else [])
    if not scores:
        return {"confidence": fallback, "confidence_score": None, "confidence_text": "", "confidence_parts": []}
    low, high = min(scores), max(scores)
    text = f"{low}/5 \u00b7 {CONFIDENCE_LABELS[low]}" if low == high else f"{low}\u2013{high}/5 \u00b7 Varies by part"
    return {
        "confidence": "high" if low >= 4 else "medium" if low >= 2 else "low",
        "confidence_score": low,
        "confidence_text": text,
        "confidence_parts": [dict(p, label=CONFIDENCE_LABELS[p["score"]]) for p in parts] if low != high else [],
    }


def _confidence_header(confidence: str, confidence_text: str = "") -> str:
    if confidence_text:
        return f"{_SCORE_EMOJI.get(_parse_score(confidence_text[:1]), '')} **Confidence {confidence_text}**".strip()
    return _CONFIDENCE_HEADERS.get((confidence or "").strip().lower(), "")


def _split_sentences(text: str) -> list[str]:
    """Split a paragraph into sentences while avoiding common abbreviations like e.g. or v2.0."""
    raw_parts = _SENTENCE_SPLIT_RE.split(text.strip())
    out: list[str] = []
    for part in raw_parts:
        p = part.strip()
        if not p:
            continue
        if out and _ABBREV_END_RE.search(out[-1]):
            out[-1] = out[-1] + " " + p
        else:
            out.append(p)
    return out


def _break_wall_of_text(text: str) -> str:
    """Turn a multi-sentence single-line block into a verdict line plus short bullet points."""
    s = (text or "").strip()
    if not s or "\n" in s:
        return s
    sents = _split_sentences(s)
    if len(sents) < 2:
        return s
    verdict = sents[0]
    bullets = "\n".join(f"\u2022 {sent}" for sent in sents[1:])
    return f"{verdict}\n\n{bullets}"


def _clean_discord_text(text: str) -> str:
    """Strip unsupported Discord Markdown (code blocks, tables, rules, headings) while keeping line breaks & bullets."""
    s = re.sub(r"```[\s\S]*?```", " ", str(text or ""))
    lines_out: list[str] = []
    for raw_ln in s.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        ln = raw_ln.strip()
        if not ln:
            if lines_out and lines_out[-1] != "":
                lines_out.append("")
            continue
        # Skip horizontal rules
        if re.match(r"^(?:---+|\*\*\*+|___+)\s*$", ln):
            continue
        # Skip markdown table separator rows like | --- | --- |
        if re.match(r"^\|?[\s:|\-]+\|[\s:|\-]*$", ln) and "-" in ln:
            continue
        # Convert table rows into compact semicolon-separated text
        if ln.startswith("|") and ln.endswith("|") and ln.count("|") >= 2:
            cells = [c.strip() for c in ln.strip("|").split("|") if c.strip()]
            ln = "; ".join(cells)
        # Strip leading markdown heading markers
        ln = re.sub(r"^#{1,6}\s+", "", ln)
        # Strip blockquote markers
        ln = re.sub(r"^>\s?", "", ln)
        # Convert markdown links [label](url) -> label
        ln = re.sub(r"\[([^\]]+)\]\((?:https?://[^\s)]+)\)", r"\1", ln)
        # Skip bare section header lines when extracting fallback summary
        if _SECTION_HEADER_LINE_RE.match(ln):
            continue
        # Normalize markdown bullets into clean Unicode bullet lines
        m_bul = re.match(r"^(?:[-*+\u2022])\s+(.*)$", ln)
        if m_bul:
            ln = "\u2022 " + re.sub(r"\s+", " ", m_bul.group(1)).strip()
        else:
            # Strip numbered list prefix for cleaner summary lines
            ln = re.sub(r"^\d+\.\s+", "", ln)
            ln = re.sub(r"\s+", " ", ln).strip()
        if ln and ln != "\u2022":
            lines_out.append(ln)
    while lines_out and lines_out[0] == "":
        lines_out.pop(0)
    while lines_out and lines_out[-1] == "":
        lines_out.pop()
    return "\n".join(lines_out)


def _truncate_discord_text(text: str, max_chars: int) -> str:
    """Truncate multi-line text to <= max_chars at a clean line, sentence, or word boundary."""
    if len(text) <= max_chars:
        return text
    budget = max(1, max_chars - 1)  # reserve 1 char for ellipsis
    window = text[:budget]
    min_keep = int(max_chars * 0.55)

    # Prefer ending cleanly at a line break keeping >= 55% of max_chars
    nl = window.rfind("\n")
    if nl >= min_keep:
        clipped = window[:nl].rstrip()
        if clipped and len(clipped) <= max_chars and not clipped.endswith("\u2022"):
            return clipped

    # Next try last sentence boundary keeping >= 55% of max_chars
    best_sent = -1
    for m in re.finditer(r"[.!?](?:\s|$)", window):
        end_idx = m.start() + 1
        if end_idx >= min_keep:
            best_sent = end_idx
    if best_sent != -1:
        clipped = window[:best_sent].rstrip()
        if len(clipped) <= max_chars:
            return clipped

    # Fall back to last whitespace boundary
    ws = max(window.rfind(" "), window.rfind("\n"))
    clipped = window[:ws] if ws > 0 else window
    clipped = clipped.rstrip(" ,;:-*`_\u2022\n")
    # Drop trailing orphan bullet marker line
    clipped = re.sub(r"\n\u2022\s*$", "", clipped)
    # Balance simple unclosed markdown emphasis markers if cut mid-span
    for marker in ("**", "`", "*"):
        if marker == "*":
            single_cnt = len(re.findall(r"(?<!\*)\*(?!\*)", clipped))
            if single_cnt % 2 == 1:
                idx = clipped.rfind("*")
                if idx != -1:
                    clipped = clipped[:idx] + clipped[idx + 1 :]
        elif clipped.count(marker) % 2 == 1:
            idx = clipped.rfind(marker)
            if idx != -1:
                clipped = clipped[:idx] + clipped[idx + len(marker) :]
    clipped = clipped.rstrip(" ,;:-*\u2022\n")
    return (clipped + "\u2026")[:max_chars]


_OFFICIAL_PROOF_SOURCE_IDS = frozenset({"1", "3", "5", "7", "8", "9", "10", "11", "12", "13", "14", "15", "card"})
_SECONDARY_ONLY_SOURCE_IDS = frozenset({"2", "6"})
_FAQ_SOURCE_ID = "4"  # the Unofficially Official FAQ: enough for a 4, never a 5
_CONFIDENCE_TAG_RE = re.compile(r"<confidence(?:\s+parts\s*=\s*\"([^\"]*)\")?\s*>\s*(high|medium|low|[1-5](?:\s*/\s*5)?)\s*</confidence>", flags=re.I)


def _parse_opposing(raw) -> list[dict]:
    """Return [{"part", "reading", "ruled_out_by"}] from the model's opposing readings; anything malformed is dropped."""
    if isinstance(raw, str):
        m = re.search(r"\[.*\]", raw, flags=re.S)
        try:
            raw = json.loads(m.group(0)) if m else []
        except ValueError:
            return []
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        clean = {
            k: re.sub(r"\s+", " ", _strip_invalid_citations(str(item.get(k) or ""))).strip()
            for k in ("part", "reading", "ruled_out_by")
        }
        clean["part"] = _part_name(clean["part"])
        if re.match(r"(?i)^(?:none|n/?a|not ruled out|nothing)\b[\s.]*$", clean["ruled_out_by"]):
            clean["ruled_out_by"] = ""
        if clean["reading"] and not re.match(r"(?i)^(?:none|n/?a|no opposing reading)\b", clean["reading"]):
            out.append(clean)
    return out


def _cap_unrefuted(score: int, parts: list[dict], opposing: list[dict]) -> tuple[int, list[dict]]:
    """A part whose opposing reading no quoted text rules out is disputed: it can't score above 2."""
    open_items = [o for o in opposing if not o["ruled_out_by"]]
    if not open_items:
        return score, parts
    if parts:
        open_parts = {o["part"] for o in open_items}
        parts = [dict(p, score=min(p["score"], 2)) if p["part"] in open_parts else p for p in parts]
        return min([score] + [p["score"] for p in parts]), parts
    return min(score, 2), parts


def _counterarguments_markdown(opposing: list[dict], conf_fields: dict) -> str:
    """List the counterarguments official text rules out. Disputed parts already give every reading in the verdict."""
    by_part = {p["part"]: p["score"] for p in conf_fields.get("confidence_parts") or []}
    overall = conf_fields.get("confidence_score") or 0
    lines = []
    for o in opposing:
        if not o["ruled_out_by"] or by_part.get(o["part"], overall) < 4:
            continue
        lead = f"**Part {o['part']}:** " if o["part"] else ""
        lines.append(f"- {lead}{o['reading']}\n  **Ruled out by:** {o['ruled_out_by']}")
    if not lines:
        return ""
    return f"### Counterargument{'s' if len(lines) > 1 else ''} considered\n\n" + "\n".join(lines)


# The opposing-readings block, also when the model forgets to close it
_OPPOSING_TAG_RE = re.compile(r"<opposing>.*?(?:</opposing>|(?=<confidence)|(?=<discord_summary)|\Z)", flags=re.I | re.S)


def _extract_phase2_confidence(text: str) -> tuple[dict, str]:
    """Extract <confidence parts="1:4, 2:2">2</confidence> (or high|medium|low) from Phase 2 text and strip the tag.

    Returns (result confidence fields, or {} without a tag; remaining text).
    """
    raw = _OPPOSING_TAG_RE.sub("", text or "")
    m = _CONFIDENCE_TAG_RE.search(raw)
    if not m:
        return {}, raw.strip()
    parts = _parse_score_parts([
        {"part": a, "score": b} for a, b in re.findall(r"([^\s:,]+)\s*:\s*([1-5])\b", m.group(1) or "")
    ])
    score = _parse_score(m.group(2))
    opposing = _OPPOSING_TAG_RE.search(text or "")
    if score and opposing:
        score, parts = _cap_unrefuted(score, parts, _parse_opposing(opposing.group(0)))
    conf = _score_fields(score, parts, fallback=m.group(2).strip().lower())
    stripped = (raw[: m.start()] + raw[m.end() :]).strip()
    stripped = re.sub(r"\n{3,}", "\n\n", stripped)
    return conf, stripped


MAX_SOURCE_ID = 15
_CITATION = r"`?\[\d+(?:\s*[,;]\s*\d+)*\](?!\()`?"
_CITATION_RUN_RE = re.compile(rf"[ \t]*{_CITATION}(?:[ \t]*[,;]?[ \t]*{_CITATION})*")


def _strip_invalid_citations(text: str) -> str:
    """Drop [n] citations that aren't one of the numbered sources, for example a copied chunk id."""
    def fix(m: re.Match) -> str:
        nums = [int(n) for n in re.findall(r"\d+", m.group(0))]
        valid = [n for n in nums if 1 <= n <= MAX_SOURCE_ID]
        if len(valid) == len(nums):
            return m.group(0)
        if not valid:
            return ""
        lead = " " if m.group(0)[0] in " \t" else ""
        return lead + "[" + ", ".join(str(n) for n in dict.fromkeys(valid)) + "]"

    return _CITATION_RUN_RE.sub(fix, text or "")


TIRULES_LINK_HOSTS = {"tirules2.com", "www.tirules2.com", "homebrew.tirules2.com"}


def _is_http_url(url) -> bool:
    try:
        parts = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _safe_tirules_links(links) -> list[dict]:
    """Keep only model-supplied note links that point at https://tirules2.com hosts."""
    safe = []
    for link in links if isinstance(links, list) else []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        # netloc, not hostname: also rejects userinfo ("user@tirules2.com") and ports, like isSiteUrl() in askjolnar.php
        if parts.scheme == "https" and parts.netloc.lower() in TIRULES_LINK_HOSTS:
            safe.append({**link, "url": url})
    return safe


def _calibrate_phase1_confidence(
    confidence: str,
    cited_sources: list,
    needs_web_search: bool,
) -> tuple[str, bool]:
    """Apply deterministic confidence guardrails to Phase 1 output."""
    conf = str(confidence or "low").strip().lower()
    if conf not in ("high", "medium", "low"):
        conf = "low"
    needs_web = bool(needs_web_search) or conf != "high"
    if needs_web and conf == "high":
        conf = "medium"

    extracted_ids: list[str] = []
    for item in (cited_sources or []):
        if not isinstance(item, dict):
            continue
        raw_sid = str(item.get("source_id") or "").strip().lower()
        if not raw_sid:
            continue
        nums = re.findall(r"\d+", raw_sid)
        extracted_ids.extend(nums)
        if "card" in raw_sid:
            extracted_ids.append("card")

    if (
        conf == "high"
        and extracted_ids
        and all(sid in _SECONDARY_ONLY_SOURCE_IDS for sid in extracted_ids)
    ):
        conf = "medium"
        needs_web = True
    return conf, needs_web


def _calibrate_scores(
    score: int,
    parts: list[dict],
    cited_sources: list,
    needs_web_search: bool,
) -> tuple[int, list[dict], bool]:
    """Cap scores by the sources cited: 3 for community sources alone, 4 if the Unofficially Official FAQ is
    the best of them. Search the web for anything scored 3 or lower."""
    _, only_secondary = _calibrate_phase1_confidence("high", cited_sources, False)
    ids = {n for s in cited_sources or [] if isinstance(s, dict)
           for n in re.findall(r"\d+|card", str(s.get("source_id") or "").lower())}
    cap = 3 if only_secondary else 4 if _FAQ_SOURCE_ID in ids and ids <= _SECONDARY_ONLY_SOURCE_IDS | {_FAQ_SOURCE_ID} else 5
    if cap < 5:
        score = min(score, cap)
        parts = [dict(p, score=min(p["score"], cap)) for p in parts]
    lowest = min([score] + [p["score"] for p in parts])
    return score, parts, bool(needs_web_search) or lowest <= 3


def compress_for_discord(
    answer_markdown: str,
    *,
    confidence: str = "",
    confidence_text: str = "",
    raw_summary: str = "",
    max_chars: int = DISCORD_SUMMARY_MAX_CHARS,
) -> str:
    """Guarantee a scannable Discord summary within max_chars, with confidence header, verdict, and bullets."""
    source_text = raw_summary.strip() if (raw_summary and raw_summary.strip()) else (answer_markdown or "")
    source_text = re.sub(r"</?(?:discord_summary|confidence)(?:\s[^>]*)?>", " ", source_text, flags=re.I)
    cleaned = _clean_discord_text(source_text)
    if not cleaned and raw_summary:
        cleaned = _clean_discord_text(answer_markdown or "")

    conf = (confidence or "").strip().lower()
    m_pref = _INLINE_CONF_PREFIX_RE.match(cleaned)
    if m_pref:
        found_conf = (m_pref.group(1) or m_pref.group(2) or conf).lower()
        body = cleaned[m_pref.end():].strip()
        body = _break_wall_of_text(body)
        hdr = _confidence_header(found_conf, confidence_text) or f"**Confidence: {found_conf.title()}**"
        out = f"{hdr}\n\n{body}" if body else hdr
    else:
        body = _break_wall_of_text(cleaned)
        hdr = _confidence_header(conf, confidence_text)
        if hdr and not body.startswith(hdr):
            out = f"{hdr}\n\n{body}" if body else hdr
        else:
            out = body

    return _truncate_discord_text(out, max_chars)


_FENCE_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)


def _parse_json_lenient(text: str) -> dict | None:
    s = (text or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s, strict=False)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    for m in _FENCE_BLOCK_RE.finditer(s):
        block = m.group(1).strip()
        try:
            obj = json.loads(block, strict=False)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder(strict=False)
    for idx, ch in enumerate(s):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(s, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _execute_tool(conn, name: str, args: dict, scope: str) -> tuple[str, list[dict]]:
    if name == "search_primary_sources":
        limit = min(int(args.get("limit") or 6), 12)
        rows = retrieval.search_primary(
            conn, args.get("query", ""), scope=scope, source_ids=args.get("source_ids"), limit=limit
        )
        return _format_primary_block(rows), rows
    if name == "lookup_card_text":
        limit = min(int(args.get("limit") or 6), 10)
        rows = retrieval.lookup_cards(
            conn, args.get("query", ""), scope=scope, category=args.get("category"), limit=limit
        )
        return _format_cards_block(rows), rows
    if name == "search_site_notes":
        limit = min(int(args.get("limit") or 6), 10)
        rows = retrieval.search_site_notes(conn, args.get("query", ""), scope=scope, limit=limit)
        return _format_notes_block(rows), rows
    if name == "read_more_context":
        cid = int(args.get("chunk_id") or 0)
        win = min(int(args.get("window") or 1), 2)
        rows = retrieval.get_chunk_context(conn, cid, scope=scope, window=win)
        if not rows:
            return "(chunk not found)", []
        return "\n\n---\n\n".join(
            f"{_chunk_handle(r, True)}[{r['source_name']} | {r['section']}]\n{r['content']}" for r in rows
        ), rows
    return f"(unknown tool: {name})", []


def _summarize_sources(primary_rows: list[dict], card_rows: list[dict], note_rows: list[dict]) -> list[str]:
    labels = []
    seen = set()
    for r in primary_rows:
        lbl = f"[{r['source_id']}] {r['source_name']}"
        if lbl not in seen:
            seen.add(lbl)
            labels.append(lbl)
    if card_rows:
        names = ", ".join(r["title"] for r in card_rows[:4])
        labels.append(f"Cards ({len(card_rows)}): {names}")
    if note_rows:
        off_n = sum(1 for r in note_rows if r["kind"] == "site_note")
        hb_n = sum(1 for r in note_rows if r["kind"] == "homebrew_note")
        if off_n:
            labels.append(f"tirules2.com notes ({off_n}, reference only)")
        if hb_n:
            labels.append(f"homebrew notes ({hb_n}, unofficial)")
    return labels


def ask(
    question: str,
    *,
    scope: str = "official",
    db_path: str = retrieval.DEFAULT_DB,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    brave_api_key: str | None = None,
    bgg_token: str | None = None,
    bgg_cache_get=None,
    bgg_cache_put=None,
    dry_run: bool = False,
    thinking_level: str = "medium",
    max_tool_rounds: int = 2,
    on_progress=None,
    note_search: bool = True,
) -> dict:
    """Run Jol-Nar Rules Bot on a question and return a structured result dict."""
    t0 = time.monotonic()

    def emit(stage: str, message: str, **extra):
        if on_progress:
            on_progress({"stage": stage, "message": message, "elapsed_s": round(time.monotonic() - t0, 2), **extra})

    scope = "homebrew" if scope == "homebrew" else "official"
    emit("searching", f"Searching {'official + Discordant Stars homebrew' if scope == 'homebrew' else 'official'} sources…")

    conn = retrieval.open_db(db_path)
    try:
        primary_rows = retrieval.search_primary(conn, question, scope=scope, limit=8, expand_synonyms=True)
        card_rows = retrieval.lookup_cards(conn, question, scope=scope, limit=6)
        seen_cards = {r["id"] for r in card_rows}
        card_rows += [r for r in retrieval.lookup_rule_cards(conn, question) if r["id"] not in seen_cards]
        # First, so the web pass, which only gets the top sources, keeps them
        linked = retrieval.lookup_linked_rulings(conn, question, card_rows)
        primary_rows = linked + [r for r in primary_rows if r["id"] not in {x["id"] for x in linked}]
        note_rows = retrieval.search_site_notes(conn, question, scope=scope, limit=8)

        usage = _empty_usage()
        # The site's notes use players' words, so they lead to rulings a search of the sources misses:
        # search them, then hand over the source quotes in their proofs
        proof_rows = []
        if note_search:
            proof_rows = retrieval.search_note_proofs(conn, _question_parts(question))
            by_card = retrieval.search_proofs_by_card(conn, question, card_rows)
            proof_rows += [f for f in by_card if f not in proof_rows]
            seen_primary = {r["id"] for r in primary_rows}
            passages = dict.fromkeys(
                p["chunk_id"] for f in proof_rows for p in f["proofs"][:2]
                if p["chunk_id"] is not None and p["chunk_id"] not in seen_primary
            )
            primary_rows = primary_rows + retrieval.get_chunks(conn, list(passages)[:MAX_PROOF_PASSAGES])
        retrieved = {
            "primary": primary_rows,
            "cards": card_rows,
            "notes": note_rows,
            "proofs": proof_rows,
            "tool_calls": [],
        }

        source_summary = _summarize_sources(primary_rows, card_rows, note_rows)
        emit(
            "reading",
            "Reading " + ("; ".join(source_summary) if source_summary else "no direct local hits"),
            sources=source_summary,
            counts={"primary": len(primary_rows), "cards": len(card_rows), "notes": len(note_rows)},
        )

        if dry_run:
            emit("done", "Dry run complete (no Gemini API call).")
            return {
                "question": question,
                "scope": scope,
                "model": model,
                "dry_run": True,
                "confidence": "dry_run",
                "used_web_search": False,
                "uncertainty_reason": "",
                "answer_markdown": "",
                "discord_summary": "",
                "cited_sources": [],
                "tirules_links": [
                    {"title": f"{r['title']} — {r['section']}", "url": r["url"], "citations": r["citations"], "note": r["content"][:160]}
                    for r in note_rows[:6]
                ],
                "web_queries": [],
                "web_sources": [],
                "usage": usage,
                "cost": estimate_cost(usage),
                "elapsed_s": round(time.monotonic() - t0, 2),
                "retrieved": retrieved,
            }

        key = api_key or os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set. Export GEMINI_API_KEY or run with --dry-run.")

        # Build initial user prompt
        off_notes = [r for r in note_rows if r["kind"] == "site_note"]
        hb_notes = [r for r in note_rows if r["kind"] == "homebrew_note"]

        proofs_block = _format_proofs_block(proof_rows, {r["id"] for r in primary_rows})
        user_prompt = f"""MODE: {"HOMEBREW SITE (official rules + unofficial Discordant Stars)" if scope == "homebrew" else "MAIN SITE (official rules ONLY — never mention or invent homebrew)"}

QUESTION:
{question}

=== PRIMARY SOURCES (PROOF — Sources 1-15) ===
{_format_primary_block(primary_rows)}

=== SOURCE QUOTES FOR RELATED RULINGS (PROOF: cite the source number; many are about other components, so check that the principle carries over) ===
{proofs_block}

=== CARD & COMPONENT TEXT ===
{_format_cards_block(card_rows)}

=== TIRULES2.COM NOTES (REFERENCE ONLY — NEVER USE AS PROOF) ===
{_format_notes_block(off_notes)}
"""
        if scope == "homebrew":
            user_prompt += f"""
=== HOMEBREW NOTES (UNOFFICIAL DISCORDANT STARS — NOT VERIFIED, *) ===
{_format_notes_block(hb_notes)}
"""

        contents = [{"role": "user", "parts": [{"text": user_prompt}]}]

        # Phase 1: Local Sources + custom tool calls (NO google_search attached)
        phase1_data = None
        for round_idx in range(max_tool_rounds + 1):
            is_last_round = round_idx == max_tool_rounds
            emit(
                "thinking",
                "Analyzing official sources…" if round_idx == 0 else "Synthesizing follow-up lookups…",
                round=round_idx + 1,
            )
            payload = {
                "system_instruction": {"parts": [{"text": SYSTEM_PHASE1}]},
                "contents": contents,
                "generationConfig": {
                    "temperature": 0.0,
                    "thinkingConfig": {
                        "thinkingLevel": "low" if round_idx < max_tool_rounds else thinking_level,
                    },
                },
            }
            if not is_last_round:
                payload["tools"] = [{"function_declarations": TOOL_DECLARATIONS}]
            else:
                payload["generationConfig"]["responseMimeType"] = "application/json"

            resp = call_gemini(key, model, payload)
            _add_usage(usage, resp)

            candidates = resp.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini returned no candidates: {json.dumps(resp)[:400]}")
            cand = candidates[0]
            content = cand.get("content") or {"role": "model", "parts": []}
            parts = content.get("parts") or []
            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]

            if fn_calls and not is_last_round:
                contents.append(content)
                fn_responses = []
                for fc in fn_calls:
                    fname = fc.get("name", "")
                    fargs = fc.get("args") or {}
                    emit("tool_call", f"Checking {fname}: {fargs.get('query', fargs.get('chunk_id', ''))}", tool=fname, args=fargs)
                    text_out, rows = _execute_tool(conn, fname, fargs, scope=scope)
                    retrieved["tool_calls"].append({"name": fname, "args": fargs, "hits": len(rows)})
                    # Track newly fetched proof rows for Phase 2 handoff
                    if fname == "search_primary_sources":
                        existing = {r["id"] for r in retrieved["primary"]}
                        retrieved["primary"].extend(r for r in rows if r["id"] not in existing)
                    elif fname == "lookup_card_text":
                        existing = {r["id"] for r in retrieved["cards"]}
                        retrieved["cards"].extend(r for r in rows if r["id"] not in existing)
                    elif fname == "search_site_notes":
                        existing = {r["id"] for r in retrieved["notes"]}
                        retrieved["notes"].extend(r for r in rows if r["id"] not in existing)
                    fn_responses.append({
                        "functionResponse": {
                            "name": fname,
                            "response": {"result": text_out},
                        }
                    })
                contents.append({"role": "user", "parts": fn_responses})
                continue

            raw_text = _extract_text_parts(cand)
            phase1_data = _parse_json_lenient(raw_text)
            if phase1_data is None and raw_text.strip():
                repair_prompt = (
                    "Convert the following Jol-Nar Rules Bot response into valid JSON matching the exact "
                    "Phase 1 schema without changing the ruling, confidence score, or citations:\n"
                    '{"confidence_score":1|2|3|4|5,"confidence_parts":[{"part":"1","score":4}],"needs_web_search":true|false,'
                    '"uncertainty_reason":"string","web_search_queries":["..."],'
                    '"answer_markdown":"string","discord_summary":"string (under 800 chars)",'
                    '"cited_sources":[{"source_id":"...","label":"...","quote":"..."}],'
                    '"tirules_links":[{"title":"...","url":"...","note":"...","citations":"..."}]}\n\n'
                    "RESPONSE TO CONVERT:\n"
                    f"{raw_text}"
                )
                repair_payload = {
                    "system_instruction": {
                        "parts": [{"text": "You convert rules answers into valid JSON matching the requested schema. Return ONLY JSON."}]
                    },
                    "contents": [{"role": "user", "parts": [{"text": repair_prompt}]}],
                    "generationConfig": {
                        "temperature": 0.0,
                        "responseMimeType": "application/json",
                        "thinkingConfig": {"thinkingLevel": "minimal"},
                    },
                }
                try:
                    repair_resp = call_gemini(key, model, repair_payload)
                    _add_usage(usage, repair_resp)
                    rep_cands = repair_resp.get("candidates") or []
                    if rep_cands:
                        phase1_data = _parse_json_lenient(_extract_text_parts(rep_cands[0]))
                except Exception as e:
                    sys.stderr.write(f"[jolnar] Phase 1 JSON repair call failed: {e}\n")
            if phase1_data is None:
                sys.stderr.write("[jolnar] Phase 1 response could not be parsed as JSON; falling back to Phase 2\n")
                phase1_data = {
                    "confidence": "medium",
                    "needs_web_search": True,
                    "uncertainty_reason": "Verifying local findings with external rulings.",
                    "web_search_queries": [f"Twilight Imperium 4 {question[:100]}"],
                    "answer_markdown": raw_text,
                    "cited_sources": [],
                    "tirules_links": [],
                }
            break

        cited_sources = phase1_data.get("cited_sources") or []
        tirules_links = _safe_tirules_links(phase1_data.get("tirules_links"))
        wants_web = bool(phase1_data.get("needs_web_search"))
        parts = _parse_score_parts(phase1_data.get("confidence_parts"))
        score = _parse_score(phase1_data.get("confidence_score")) or min((p["score"] for p in parts), default=None)
        if score:
            score, parts, needs_web = _calibrate_scores(score, parts, cited_sources, wants_web)
            conf_fields = _score_fields(score, parts)
        else:
            legacy, needs_web = _calibrate_phase1_confidence(phase1_data.get("confidence"), cited_sources, wants_web)
            conf_fields = _score_fields(None, [], fallback=legacy)
        opposing = _parse_opposing(phase1_data.get("opposing_readings"))
        if score:
            score, parts = _cap_unrefuted(score, parts, opposing)
            needs_web = needs_web or score <= 3
            conf_fields = _score_fields(score, parts)
        uncertainty_reason = str(phase1_data.get("uncertainty_reason") or "").strip()
        web_queries = []
        web_sources = []
        final_markdown = _strip_invalid_citations(str(phase1_data.get("answer_markdown") or "")).strip()
        raw_discord_summary = _strip_invalid_citations(str(phase1_data.get("discord_summary") or "")).strip()

        # Phase 2: Conditional BGG forum backup + Google Search Grounding
        if needs_web:
            suggested = _sanitize_web_queries(phase1_data.get("web_search_queries") or [])
            eff_brave_key = (
                os.environ.get("BRAVE_API_KEY", "").strip()
                if brave_api_key is None
                else str(brave_api_key).strip()
            )
            eff_bgg_token = (
                os.environ.get("BGG_API_TOKEN", "").strip()
                if bgg_token is None
                else str(bgg_token).strip()
            )
            bgg_threads: list[dict] = []
            forum_sources: list[dict] = []
            if eff_brave_key:
                emit("forum_search", "Searching BoardGameGeek rules forums…")
                try:
                    bgg_threads, forum_sources = forum_search.gather_bgg_forum_context(
                        question,
                        suggested_queries=suggested,
                        brave_api_key=eff_brave_key,
                        bgg_token=eff_bgg_token,
                        max_threads=3,
                        cache_get=bgg_cache_get,
                        cache_put=bgg_cache_put,
                    )
                except Exception as e:
                    sys.stderr.write(f"[jolnar] BGG forum search error: {e}\n")
                    bgg_threads, forum_sources = [], []
            if bgg_threads:
                retrieved["bgg_threads"] = [
                    {
                        "thread_id": str(t.get("thread_id") or ""),
                        "title": str(t.get("title") or ""),
                        "url": str(t.get("url") or ""),
                        "num_articles": int(t.get("num_articles") or 0),
                        "has_designer_post": bool(t.get("has_designer_post")),
                        "fetched": bool(t.get("fetched")),
                        "post_count": len(t.get("posts") or []),
                    }
                    for t in bgg_threads
                ]

            emit(
                "web_search",
                f"Primary sources inconclusive ({uncertainty_reason or 'confidence ' + (conf_fields['confidence_text'] or conf_fields['confidence'])}) — checking web rulings…",
                reason=uncertainty_reason,
                queries=suggested,
            )
            bgg_section = ""
            if bgg_threads:
                bgg_section = (
                    "\n=== BOARDGAMEGEEK FORUM THREADS RETRIEVED ===\n"
                    f"{forum_search.format_bgg_threads_block(bgg_threads)}\n"
                )
            p2_prompt = f"""QUESTION:
{question}

MODE: {"HOMEBREW SITE (official + unofficial Discordant Stars)" if scope == "homebrew" else "MAIN SITE (official rules only)"}

WHY LOCAL SOURCES WERE UNCERTAIN:
{uncertainty_reason or "Confidence was " + (conf_fields["confidence_text"] or conf_fields["confidence"])}

SUGGESTED WEB QUERIES TO CONSIDER:
{json.dumps(suggested)}

OPPOSING READINGS FOUND SO FAR:
{json.dumps(opposing, ensure_ascii=False)[:4000] if opposing else "(none recorded)"}

DRAFT FINDINGS FROM LOCAL PRIMARY SOURCES (do NOT treat tirules2 notes as proof):
{final_markdown}

LOCAL PRIMARY SOURCES RETRIEVED:
{_format_primary_block(retrieved["primary"][:12], handles=False)}

SOURCE QUOTES FOR RELATED RULINGS (many are about other components, so check that the principle carries over):
{_format_proofs_block(proof_rows, set())}

LOCAL CARD & COMPONENT TEXT:
{_format_cards_block(retrieved["cards"][:12], handles=False)}
{bgg_section}
Do NOT search, quote, or cite tirules2.com, tirules.com, any fork/mirror of tirules (e.g. GitHub/Pages/Vercel/Netlify forks), or any third-party site that reposts or quotes the Living Rules Reference (LRR).
Search the web only for official FFG/Asmodee updates/errata, BGG rulings, RulesPal, TI4 Wiki, or r/twilightimperium / SCPT / Discord discussions addressing this uncertainty, then write the final user-facing Markdown answer."""

            p2_payload = {
                "system_instruction": {"parts": [{"text": SYSTEM_PHASE2}]},
                "contents": [{"role": "user", "parts": [{"text": p2_prompt}]}],
                "tools": [{"google_search": {}}],
                "generationConfig": {
                    "temperature": 0.0,
                    "thinkingConfig": {"thinkingLevel": thinking_level},
                },
            }
            resp2 = call_gemini(key, model, p2_payload)
            _add_usage(usage, resp2)
            cands2 = resp2.get("candidates") or []
            seen_web = set()
            seen_urls = set()
            for fs in forum_sources:
                f_url = str(fs.get("url") or "").strip()
                f_title = str(fs.get("title") or f_url).strip()
                if not f_url or _is_excluded_web_source(f_title, f_url):
                    continue
                if f_url in seen_urls:
                    continue
                seen_urls.add(f_url)
                seen_web.add((f_title, f_url))
                web_sources.append({"title": f_title, "url": f_url})
            if cands2:
                cand2 = cands2[0]
                p2_raw = _extract_text_parts(cand2)
                if p2_raw:
                    p2_conf, p2_no_conf = _extract_phase2_confidence(p2_raw)
                    p2_summary, p2_body = _extract_discord_summary_tag(p2_no_conf)
                    p2_opposing = _OPPOSING_TAG_RE.search(p2_raw)
                    if p2_opposing:
                        opposing = _parse_opposing(p2_opposing.group(0))
                    if p2_conf:
                        conf_fields = p2_conf
                    final_markdown = _strip_invalid_citations(p2_body).strip() or final_markdown
                    raw_discord_summary = _strip_invalid_citations(p2_summary)
                gm = cand2.get("groundingMetadata") or {}
                web_queries = list(gm.get("webSearchQueries") or [])
                usage["web_search_queries"] += len(web_queries)
                for chunk in gm.get("groundingChunks") or []:
                    web = chunk.get("web") or {}
                    uri = web.get("uri") or ""
                    if not uri:
                        continue
                    title = web.get("title") or uri
                    if _is_excluded_web_source(title, uri):
                        continue
                    norm_uri = uri.rstrip("/")
                    key_pair = (title, uri)
                    if key_pair in seen_web or uri in seen_urls or norm_uri in seen_urls:
                        continue
                    seen_web.add(key_pair)
                    seen_urls.add(uri)
                    seen_urls.add(norm_uri)
                    web_sources.append({
                        "title": title,
                        "url": uri,
                    })
        else:
            emit("writing", "Settled by official sources — finalizing answer…")

        discord_summary = compress_for_discord(
            final_markdown,
            confidence=conf_fields["confidence"],
            confidence_text=conf_fields["confidence_text"],
            raw_summary=raw_discord_summary,
        )
        counterarguments = _counterarguments_markdown(opposing, conf_fields)
        if counterarguments:
            final_markdown = f"{final_markdown}\n\n{counterarguments}"
        emit("done", "Answer ready.", used_web_search=needs_web, confidence=conf_fields["confidence"])
        return {
            "question": question,
            "scope": scope,
            "model": model,
            "dry_run": False,
            **conf_fields,
            "used_web_search": needs_web,
            "uncertainty_reason": uncertainty_reason,
            "answer_markdown": final_markdown,
            "discord_summary": discord_summary,
            "cited_sources": cited_sources,
            "tirules_links": tirules_links,
            "web_queries": web_queries,
            "web_sources": [s for s in web_sources if _is_http_url(s.get("url"))],
            "usage": usage,
            "cost": estimate_cost(usage),
            "elapsed_s": round(time.monotonic() - t0, 2),
            "retrieved": retrieved,
        }
    finally:
        conn.close()


def _print_result(res: dict, verbose: bool) -> None:
    print("=" * 72)
    print(f"JOL-NAR RULES BOT ({res['scope'].upper()}) | confidence={res.get('confidence_text') or res['confidence']} | web={res['used_web_search']} | {res['elapsed_s']}s")
    print("=" * 72)
    if res["dry_run"]:
        ret = res["retrieved"]
        print(f"\nPRIMARY SOURCES ({len(ret['primary'])}):")
        for r in ret["primary"]:
            print(f"  [id={r['id']}] [Source {r['source_id']}: {r['source_name']}] {r['title']} ({r['section']})")
            if verbose:
                print("   ", r["content"][:220].replace("\n", " "))
        print(f"\nCARDS & COMPONENTS ({len(ret['cards'])}):")
        for r in ret["cards"]:
            tag = "HB" if r["scope"] == "homebrew" else "OFF"
            sup = " [SUP]" if r["removed"] else ""
            print(f"  [id={r['id']}] [{tag}{sup}] {r['title']} ({r['section']})")
            if verbose:
                print("   ", r["content"][:220].replace("\n", " "))
        print(f"\nTIRULES2 / HOMEBREW NOTES ({len(ret['notes'])}, reference only / is_proof=0):")
        for r in ret["notes"]:
            print(f"  [{r['kind']}] {r['title']} — {r['section']} [cites: {r['citations'] or 'none'}]")
            print(f"    {r['content'][:180]}")
            if verbose:
                print(f"    URL: {r['url']}")
        return

    print("\n" + res["answer_markdown"])
    if res["tirules_links"]:
        print("\n--- Relevant tirules2.com Notes (reference only, not proof) ---")
        for ln in res["tirules_links"]:
            print(f"  - {ln.get('title')} [{ln.get('citations', '')}]: {ln.get('url')}")
    if res["web_queries"]:
        print(f"\n--- Web Search Queries ({len(res['web_queries'])}) ---")
        for q in res["web_queries"]:
            print(f"  - {q}")
    if res["web_sources"]:
        print("\n--- Web Sources ---")
        for s in res["web_sources"][:8]:
            print(f"  - {s['title']}: {s['url']}")

    u, c = res["usage"], res["cost"]
    print(
        f"\n--- Usage & Cost ({res['model']}) ---\n"
        f"  Calls: {u['api_calls']} | In: {u['input_tokens']:,} (cached: {u['cached_tokens']:,}) "
        f"| Out: {u['output_tokens']:,} | Thoughts: {u['thoughts_tokens']:,} | Web queries: {u['web_search_queries']}\n"
        f"  Est. cost: ${c['total_cost_in_free_search_usd']:.4f} (free search tier) "
        f"/ ${c['total_cost_post_free_usd']:.4f} (post-free search)"
    )


def main():
    ap = argparse.ArgumentParser(description="Ask Jol-Nar Rules Bot a TI4 rules question.")
    ap.add_argument("question", help="TI4 rules question")
    ap.add_argument("--homebrew", action="store_true", help="Include Discordant Stars homebrew notes & cards")
    ap.add_argument("--dry-run", action="store_true", help="Run local retrieval only (no Gemini API call)")
    ap.add_argument("--verbose", action="store_true", help="Print progress events and snippet previews")
    ap.add_argument("--json", action="store_true", help="Output raw JSON")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"Gemini model ID (default: {DEFAULT_MODEL})")
    ap.add_argument("--thinking-level", default="medium", choices=["minimal", "low", "medium", "high"])
    ap.add_argument("--db", default=retrieval.DEFAULT_DB, help="Path to corpus.sqlite")
    args = ap.parse_args()

    def progress(ev):
        if args.verbose and not args.json:
            print(f"[{ev['elapsed_s']:5.2f}s] {ev['stage']}: {ev['message']}", file=sys.stderr)

    res = ask(
        args.question,
        scope="homebrew" if args.homebrew else "official",
        db_path=args.db,
        model=args.model,
        dry_run=args.dry_run,
        thinking_level=args.thinking_level,
        on_progress=progress,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        _print_result(res, args.verbose)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Pure-stdlib SQLite FTS5 retrieval layer for Jol-Nar Rules Bot.

Designed with zero third-party dependencies so it can be deployed directly to AWS Lambda
alongside corpus.sqlite.

Scope isolation is enforced in SQL WHERE clauses:
  - scope="official" NEVER returns rows where scope = 'homebrew'.
  - scope="homebrew" returns official primary sources, official cards, official site notes,
    AND Discordant Stars homebrew cards and notes.
"""
import json
import os
import re
import sqlite3

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB = os.path.join(ROOT, "scratch", "jolnar", "corpus.sqlite")

# Common English stop words to drop from FTS queries while keeping rules-critical words
# (when, after, before, must, may, can, cannot, without, only, all, each, other, etc.).
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by", "did",
    "do", "does", "doing", "for", "from", "get", "gets", "got", "had", "has", "have",
    "he", "her", "here", "his", "how", "i", "if", "in", "into", "is", "it", "its",
    "just", "me", "my", "no", "not", "of", "on", "or", "our", "out", "she", "so",
    "some", "such", "than", "that", "the", "their", "them", "then", "there", "these",
    "they", "this", "those", "to", "too", "up", "us", "very", "was", "we", "were",
    "what", "where", "which", "while", "who", "whom", "why", "will", "with", "would",
    "you", "your", "say", "happens", "happen", "player", "players", "question", "mean",
    "work", "works", "want", "wants", "able", "also", "still", "even", "already",
    "using", "use", "used", "game", "ti4", "twilight", "imperium", "rule", "rules",
    "ruling", "rulings", "according", "specifically", "particular", "example", "suppose",
    "someone", "something", "anything", "one", "two", "three", "four", "first", "second",
}

# Rules-timing words we keep only in OR/ranking queries, not as strict AND requirements
SOFT_RULE_WORDS = {
    "when", "after", "before", "during", "must", "may", "can", "cannot", "without",
    "only", "all", "each", "other", "another", "same", "more", "less", "instead",
    "resolve", "resolves", "resolving", "trigger", "triggers", "still", "now", "have",
    "give", "gives", "make", "makes", "take", "takes", "place", "places", "placed",
    "count", "counts", "affect", "affected", "cause", "causes", "causing",
}


def open_db(db_path: str = DEFAULT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def fold_text(s: str) -> str:
    return (
        s.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )


# Shorthand players type that never appears in the card or rules text, so a search on it finds nothing
_SHORTHAND = {
    "ac": "action card", "acs": "action cards",
    "bt": "breakthrough", "bts": "breakthroughs",
    "cc": "command token", "ccs": "command tokens",
    "dn": "dreadnought", "dns": "dreadnoughts",
    "ff": "fighters", "inf": "infantry",
    "pn": "promissory note", "pns": "promissory notes",
    "sc": "strategy card", "scs": "strategy cards",
    "sd": "space dock", "sds": "space docks",
    "sftt": "support for the throne",
    "tg": "trade good", "tgs": "trade goods",
    "vp": "victory point", "vps": "victory points",
    "ws": "war sun",
}
_SHORTHAND_RE = re.compile(r"(?<![\w'\u2019-])(" + "|".join(sorted(_SHORTHAND, key=len, reverse=True)) + r")(?![\w'\u2019-])", re.I)

# "pds2", "cruiser2": cards say "PDS II". With a space, only PDS: "2 cruisers 2 fighters" is a count
_UNIT_LEVEL_RE = re.compile(
    r"\b(pds|carrier|cruiser|destroyer|dreadnought|dread|fighter|infantry|space dock|dn|sd)-?([12])\b"
    r"|(?<!\d )\b(pds) ([12])\b(?! (?:pds|infantry|fighters?|mechs?|ships?))", re.I)


def expand_shorthand(query: str) -> str:
    """Spell out player shorthand ("argent bt" -> "argent breakthrough") for searching."""
    q = _UNIT_LEVEL_RE.sub(lambda m: (m[1] or m[3]) + (" I" if (m[2] or m[4]) == "1" else " II"), str(query or ""))
    return _SHORTHAND_RE.sub(lambda m: _SHORTHAND[m.group(1).lower()], q)


def extract_terms(query: str) -> tuple[list[str], list[str]]:
    """Return (quoted_phrases, keyword_tokens) safe for FTS5 MATCH."""
    q = fold_text(query)
    phrases = []
    for m in re.finditer(r'"([^"]+)"', q):
        ph = re.sub(r"[^A-Za-z0-9'\-\s]", " ", m.group(1)).strip()
        ph = re.sub(r"\s+", " ", ph)
        if ph:
            phrases.append(ph)
    q_nophrase = re.sub(r'"[^"]+"', " ", q)
    # Split on punctuation except hyphens/apostrophes inside words; also expand hyphenated terms
    raw_tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9'\-]*", q_nophrase)
    tokens = []
    seen = set()
    for tok in raw_tokens:
        low = tok.lower().strip("'-")
        if not low or len(low) < 2:
            continue
        if low in STOP_WORDS:
            continue
        # Strip possessive 's
        if low.endswith("'s"):
            low = low[:-2]
        if low not in seen and low not in STOP_WORDS:
            seen.add(low)
            tokens.append(low)
    return phrases, tokens


def fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def build_fts_queries(query: str) -> list[str]:
    """Return ordered FTS5 MATCH strings from strictest (AND) to relaxed (OR)."""
    phrases, tokens = extract_terms(query)
    core = [t for t in tokens if t not in SOFT_RULE_WORDS]
    all_toks = tokens[:14]
    if not phrases and not all_toks:
        return []

    queries = []
    # 1. Strict AND of phrases + core keywords (up to 6 strongest/longest)
    strict_parts = [fts_quote(p) for p in phrases]
    ranked_core = sorted(core, key=lambda w: (-len(w), w))[:6]
    strict_parts.extend(fts_quote(t) for t in ranked_core)
    if strict_parts:
        q_and = " AND ".join(strict_parts)
        queries.append(q_and)

    # 2. Slightly relaxed AND of phrases + top 3 longest core tokens
    if len(ranked_core) > 3:
        q_and3 = " AND ".join([fts_quote(p) for p in phrases] + [fts_quote(t) for t in ranked_core[:3]])
        if q_and3 not in queries:
            queries.append(q_and3)

    # 3. OR query across all phrases + tokens (ranked cleanly by BM25)
    or_parts = [fts_quote(p) for p in phrases] + [fts_quote(t) for t in all_toks]
    if or_parts:
        q_or = " OR ".join(dict.fromkeys(or_parts))
        if q_or not in queries:
            queries.append(q_or)

    return queries


def _row_to_dict(row: sqlite3.Row, score: float | None = None) -> dict:
    d = dict(row)
    if score is not None:
        d["score"] = round(float(score), 4)
    return d


def _fts_search(
    conn: sqlite3.Connection,
    query: str,
    where_sql: str,
    where_params: tuple,
    limit: int,
    min_strict: int = 3,
    authority_boost: bool = True,
) -> list[dict]:
    fts_queries = build_fts_queries(query)
    if not fts_queries:
        return []

    results = []
    seen_ids = set()

    for idx, fq in enumerate(fts_queries):
        if idx > 0 and len(results) >= min_strict:
            break
        sql = f"""
            SELECT c.id, c.kind, c.scope, c.is_proof, c.source_id, c.source_name,
                   c.authority_rank, c.title, c.section, c.url, c.citations,
                   c.removed, c.chunk_index, c.content,
                   bm25(chunks_fts, 4.5, 2.5, 1.0) AS rank_score
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
              AND {where_sql}
            ORDER BY rank_score {'+ (c.authority_rank * 0.12)' if authority_boost else ''}
            LIMIT ?
        """
        try:
            rows = conn.execute(sql, (fq,) + where_params + (limit * 2,)).fetchall()
        except sqlite3.OperationalError:
            continue

        for r in rows:
            if r["id"] in seen_ids:
                continue
            seen_ids.add(r["id"])
            results.append(_row_to_dict(r, r["rank_score"]))
            if len(results) >= limit:
                return results
    return results


_RULES_SYNONYM_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "transport",
        re.compile(
            r"(?:\b(?:move|moving|carry|carrying|pick\s+up|picking\s+up|drop\s+off|load|unload|bring|take)\b"
            r".*\b(?:infantry|fighters?|mechs?|ground\s+forces?)\b|"
            r"\b(?:infantry|fighters?|mechs?|ground\s+forces?)\b"
            r".*\b(?:move|moving|carry|carrying|pick\s+up|picking\s+up|drop\s+off|load|unload|bring|take)\b|"
            r"(?=.*\bplanets?\b)(?=.*\bships?\b)(?=.*\b(?:move|moving)\b))",
            re.I,
        ),
        "95 Transport capacity ground forces command token",
    ),
    (
        "58 movement",
        re.compile(
            r"(?=.*\b(?:command\s+tokens?|activated\s+system|locked)\b)"
            r"(?=.*\b(?:move|moving|ships?|retreat)\b)",
            re.I,
        ),
        "58 Movement tactical action command token",
    ),
    (
        "space cannon",
        re.compile(
            r"(?:\bpds\b|\b(?:shoot|shooting|fire|firing)\b.*\b(?:adjacent|ships?|wormhole|grav|plasma|entropic|through)\b)",
            re.I,
        ),
        "77 Space Cannon Offense Defense",
    ),
    (
        "15 bombardment",
        re.compile(
            r"(?=.*\b(?:bombard\w*|planetary\s+shield|war\s+sun|dreadnought)\b)"
            r"(?=.*\b(?:planet|infantry|ground\s+forces?|shield)\b)",
            re.I,
        ),
        "15 Bombardment Planetary Shield",
    ),
    (
        "87 sustain",
        re.compile(
            r"\b(?:sustain\w*|direct\s+hit|non-euclidean|duranium|cancel\s+hit\w*|absorb\w*)\b",
            re.I,
        ),
        "87 Sustain Damage",
    ),
    (
        "68 production",
        re.compile(
            r"(?=.*\b(?:build|building|produce|producing|space\s+dock)\b)"
            r"(?=.*\b(?:cost|resources?|fleet|capacity|infantry|ships?|limit)\b)",
            re.I,
        ),
        "68 Production space dock",
    ),
    (
        "49 invasion",
        re.compile(
            r"(?=.*\b(?:invade|invasion|land|landing|take\s+control|gain\s+control)\b)"
            r"(?=.*\b(?:planet|ground\s+combat|coexistence)\b)",
            re.I,
        ),
        "49 Invasion commit ground forces establish control",
    ),
    (
        "67 retreat",
        re.compile(r"\b(?:retreat|retreating|withdraw|flee)\b", re.I),
        "67 Retreat space combat command token",
    ),
]


def expand_rules_queries(query: str) -> list[str]:
    """Return up to 5 supplemental LRR queries for common TI4 rule synonyms/concepts."""
    q_low = fold_text(str(query or "")).lower()
    if not q_low:
        return []
    out: list[str] = []
    for skip_phrase, pattern, expanded in _RULES_SYNONYM_PATTERNS:
        if skip_phrase in q_low:
            continue
        if pattern.search(q_low):
            out.append(expanded)
            if len(out) >= 5:
                break
    return out


def search_primary(
    conn: sqlite3.Connection,
    query: str,
    scope: str = "official",
    source_ids: list[str] | None = None,
    limit: int = 8,
    expand_synonyms: bool = False,
) -> list[dict]:
    """Search official primary sources (Sources 1-15: PDFs + live FAQ/Q&A).

    Primary sources are always official proof (is_proof=1, scope='official').
    """
    where = ["c.kind = 'primary_source'", "c.scope = 'official'"]
    params: list = []
    if source_ids:
        placeholders = ",".join("?" for _ in source_ids)
        where.append(f"c.source_id IN ({placeholders})")
        params.extend(str(s) for s in source_ids)
    results = _fts_search(conn, query, " AND ".join(where), tuple(params), limit=limit, min_strict=4)
    if expand_synonyms and source_ids is None:
        seen_ids = {r["id"] for r in results}
        syn_where = "c.kind = 'primary_source' AND c.scope = 'official' AND c.source_id IN ('1', '7')"
        for sq in expand_rules_queries(query):
            extra = _fts_search(conn, sq, syn_where, (), limit=1, min_strict=1)
            for row in extra:
                if row["id"] not in seen_ids:
                    seen_ids.add(row["id"])
                    results.append(row)
    return results


_FACTION_ALIASES: dict[str, str] = {
    # Multi-word / full official names first
    "the arborec": "arborec",
    "the argent flight": "argent",
    "argent flight": "argent",
    "last bastion": "bastion",
    "vuil'raith cabal": "cabal",
    "vuilraith cabal": "cabal",
    "the crimson rebellion": "crimson",
    "crimson rebellion": "crimson",
    "deepwrought scholarate": "deepwrought",
    "the empyrean": "empyrean",
    "the firmament": "firmament",
    "the ghosts of creuss": "ghost",
    "ghosts of creuss": "ghost",
    "the emirates of hacan": "hacan",
    "emirates of hacan": "hacan",
    "universities of jol-nar": "jolnar",
    "jol-nar": "jolnar",
    "council keleres": "keleres",
    "l1z1x mindnet": "l1z1x",
    "barony of letnev": "letnev",
    "mahact gene-sorcerers": "mahact",
    "mentak coalition": "mentak",
    "embers of muaat": "muaat",
    "naalu collective": "naalu",
    "naaz-rokha alliance": "naaz",
    "naaz-rokha": "naaz",
    "naaz rokha": "naaz",
    "nekro virus": "nekro",
    "the nomad": "nomad",
    "the obsidian": "obsidian",
    "ral nel consortium": "ralnel",
    "ral nel": "ralnel",
    "clan of saar": "saar",
    "sardakk n'orr": "sardakk",
    "sardakk norr": "sardakk",
    "federation of sol": "sol",
    "titans of ul": "titans",
    "the winnu": "winnu",
    "xxcha kingdom": "xxcha",
    "yin brotherhood": "yin",
    "yssaril tribes": "yssaril",
    # Single-word names & common community aliases
    "arborec": "arborec",
    "argent": "argent",
    "bastion": "bastion",
    "cabal": "cabal",
    "vuilraith": "cabal",
    "vuil'raith": "cabal",
    "crimson": "crimson",
    "deepwrought": "deepwrought",
    "empyrean": "empyrean",
    "firmament": "firmament",
    "creuss": "ghost",
    "ghosts": "ghost",
    "ghost": "ghost",
    "hacan": "hacan",
    "jolnar": "jolnar",
    "keleres": "keleres",
    "l1z1x": "l1z1x",
    "letnev": "letnev",
    "barony": "letnev",
    "mahact": "mahact",
    "mentak": "mentak",
    "muaat": "muaat",
    "naalu": "naalu",
    "naaz": "naaz",
    "rokha": "naaz",
    "nekro": "nekro",
    "nomad": "nomad",
    "obsidian": "obsidian",
    "ralnel": "ralnel",
    "saar": "saar",
    "sardakk": "sardakk",
    "norr": "sardakk",
    "sol": "sol",
    "titans": "titans",
    "winnu": "winnu",
    "xxcha": "xxcha",
    "yin": "yin",
    "yssaril": "yssaril",
}

_MULTI_WORD_FACTION_ALIASES = sorted(
    ((k, v) for k, v in _FACTION_ALIASES.items() if " " in k or "-" in k or "'" in k),
    key=lambda kv: -len(kv[0]),
)
_SINGLE_WORD_FACTION_ALIASES = {
    k: v for k, v in _FACTION_ALIASES.items() if " " not in k and "-" not in k and "'" not in k
}
_FUZZY_FACTION_ALIASES = {
    k: v for k, v in _SINGLE_WORD_FACTION_ALIASES.items() if len(k) >= 5
}


def _edit_distance_le_1(a: str, b: str) -> bool:
    """Return True if Damerau-Levenshtein distance between `a` and `b` is <= 1."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diffs = [i for i in range(la) if a[i] != b[i]]
        if len(diffs) == 1:
            return True
        if len(diffs) == 2:
            i, j = diffs
            return j == i + 1 and a[i] == b[j] and a[j] == b[i]
        return False
    # One insertion/deletion
    short, long_ = (a, b) if la < lb else (b, a)
    i = j = 0
    skipped = False
    while i < len(short) and j < len(long_):
        if short[i] == long_[j]:
            i += 1
            j += 1
        elif skipped:
            return False
        else:
            skipped = True
            j += 1
    return True


def detect_factions(query: str) -> list[str]:
    """Return up to 2 matched official faction slugs in order of appearance."""
    q_low = fold_text(str(query or "")).lower()
    if not q_low:
        return []
    found: list[tuple[int, str]] = []
    seen_slugs: set[str] = set()

    # 1. Multi-word / hyphenated / apostrophe exact matches
    for alias, slug in _MULTI_WORD_FACTION_ALIASES:
        if slug in seen_slugs:
            continue
        m = re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", q_low)
        if m:
            found.append((m.start(), slug))
            seen_slugs.add(slug)

    # 2. Single-word exact token matches
    tokens = list(re.finditer(r"[a-z0-9]+", q_low))
    for m in tokens:
        tok = m.group(0)
        slug = _SINGLE_WORD_FACTION_ALIASES.get(tok)
        if slug and slug not in seen_slugs:
            found.append((m.start(), slug))
            seen_slugs.add(slug)

    # 3. Fuzzy edit-distance <= 1 match for tokens >= 5 chars (catches iargent, muatt, sardak, xxhca)
    if len(found) < 2:
        for m in tokens:
            tok = m.group(0)
            if len(tok) < 5:
                continue
            for alias, slug in _FUZZY_FACTION_ALIASES.items():
                if slug in seen_slugs:
                    continue
                if _edit_distance_le_1(tok, alias):
                    found.append((m.start(), slug))
                    seen_slugs.add(slug)
                    break

    found.sort(key=lambda pair: pair[0])
    return [slug for _, slug in found[:2]]


def _token_matches_role(tokens: list[str], target: str, *, allow_fuzzy: bool = False) -> bool:
    for t in tokens:
        if t == target or (target.endswith("y") and t == target[:-1] + "ies") or t == target + "s":
            return True
        if allow_fuzzy and len(t) >= 6 and _edit_distance_le_1(t, target):
            return True
    return False


def lookup_faction_role_cards(
    conn: sqlite3.Connection,
    query: str,
    *,
    scope: str = "official",
    limit: int = 6,
) -> list[dict]:
    """Fetch official faction component cards matching indirect role terms (e.g. 'muatt commander')."""
    slugs = detect_factions(query)
    if not slugs:
        return []
    q_low = fold_text(str(query or "")).lower()
    tokens = re.findall(r"[a-z0-9]+", q_low)
    filters: list[tuple[str, tuple]] = []

    if _token_matches_role(tokens, "breakthrough", allow_fuzzy=True):
        filters.append(("c.section LIKE 'breakthroughs | %'", ()))
    if _token_matches_role(tokens, "agent"):
        filters.append(("c.section LIKE 'leaders | %' AND c.content LIKE '%Agent:%'", ()))
    if _token_matches_role(tokens, "commander", allow_fuzzy=True):
        filters.append(("c.section LIKE 'leaders | %' AND c.content LIKE '%Commander:%'", ()))
    if _token_matches_role(tokens, "hero"):
        filters.append(("c.section LIKE 'leaders | %' AND c.content LIKE '%Hero:%'", ()))
    if _token_matches_role(tokens, "leader"):
        filters.append(("c.section LIKE 'leaders | %'", ()))
    if _token_matches_role(tokens, "flagship", allow_fuzzy=True):
        filters.append(("c.section LIKE 'units | %' AND c.content LIKE '%(type: flagship)%'", ()))
    if _token_matches_role(tokens, "mech"):
        filters.append(("c.section LIKE 'units | %' AND c.content LIKE '%(type: mech)%'", ()))
    if _token_matches_role(tokens, "promissory"):
        filters.append(("c.section LIKE 'promissory_notes | %'", ()))
    if _token_matches_role(tokens, "ability"):
        filters.append(("c.section LIKE 'abilities | %'", ()))

    is_start_or_strategy = any(
        phrase in q_low
        for phrase in ("home planet", "home system", "round 1", "turn 1", "first round", "starting", "strategy")
    ) or _token_matches_role(tokens, "planet")
    if is_start_or_strategy:
        filters.append(("c.section LIKE 'factions | %'", ()))
        filters.append(("c.section LIKE 'planets | %'", ()))
        filters.append(("c.section LIKE 'abilities | %'", ()))

    if not filters:
        return []

    results: list[dict] = []
    seen: set[int] = set()
    for slug in slugs:
        # keleres faction sheets use (keleresa), (keleresm), (keleresx)
        fac_pat = f"%({slug}%" if slug == "keleres" else f"%({slug})%"
        for role_sql, role_params in filters:
            rows = conn.execute(
                f"""
                SELECT c.id, c.kind, c.scope, c.is_proof, c.source_id, c.source_name,
                       c.authority_rank, c.title, c.section, c.url, c.citations,
                       c.removed, c.chunk_index, c.content
                FROM chunks c
                WHERE c.kind = 'card_text'
                  AND c.scope = 'official'
                  AND c.removed = 0
                  AND lower(c.section) LIKE ?
                  AND ({role_sql})
                ORDER BY c.title ASC
                LIMIT ?
                """,
                (fac_pat,) + role_params + (limit,),
            ).fetchall()
            for r in rows:
                if r["id"] not in seen:
                    seen.add(r["id"])
                    results.append(_row_to_dict(r, score=-95.0))
                    if len(results) >= limit:
                        return results
    return results


def lookup_cards(
    conn: sqlite3.Connection,
    query: str,
    scope: str = "official",
    category: str | None = None,
    limit: int = 8,
) -> list[dict]:
    """Search card & component text with exact/substring name match boost.

    Strictly excludes homebrew cards when scope != 'homebrew'.
    """
    scope_sql = "c.scope IN ('official', 'homebrew')" if scope == "homebrew" else "c.scope = 'official'"
    where = ["c.kind = 'card_text'", scope_sql]
    params: list = []
    if category:
        where.append("c.section LIKE ?")
        params.append(f"{category}%")
    where_sql = " AND ".join(where)

    results = []
    seen = set()

    # 1. Exact/substring title matches for card names mentioned in the question
    q_low = fold_text(query).lower()
    # Pull candidate card names that appear verbatim inside the query (>= 3 chars, e.g. PDS)
    # Normalize curly quotes/apostrophes/dashes on both sides.
    name_rows = conn.execute(
        f"""
        SELECT c.id, c.kind, c.scope, c.is_proof, c.source_id, c.source_name,
               c.authority_rank, c.title, c.section, c.url, c.citations,
               c.removed, c.chunk_index, c.content
        FROM chunks c
        WHERE {where_sql}
          AND length(c.title) >= 3
          AND instr(
              ?,
              lower(
                  replace(replace(replace(replace(replace(replace(
                      c.title, '’', ''''), '‘', ''''), '“', '"'), '”', '"'), '–', '-'), '—', '-')
              )
          ) > 0
        ORDER BY c.removed ASC, length(c.title) DESC
        LIMIT ?
        """,
        tuple(params) + (q_low, limit * 2),
    ).fetchall()

    generic_skip = {"move", "cost", "units", "ships", "fleet", "space", "action", "agenda", "combat", "planet"}
    for r in name_rows:
        tlow = fold_text(r["title"]).lower()
        # Require word-boundary match so "war" doesn't match "warfare" or "sol" match "resolve"
        if tlow in generic_skip and len(q_low.split()) > 3:
            continue
        if not re.search(r"(?<![a-z0-9])" + re.escape(tlow) + r"(?![a-z0-9])", q_low):
            continue
        if r["id"] not in seen:
            seen.add(r["id"])
            results.append(_row_to_dict(r, score=-99.0))
            if len(results) >= limit:
                return results

    # 1.5. Indirect faction + role matches (e.g. "muatt commander", "iargent breakthrough")
    role_hits = lookup_faction_role_cards(conn, query, scope=scope, limit=limit)
    for rh in role_hits:
        if category and not rh["section"].startswith(category):
            continue
        if rh["id"] not in seen:
            seen.add(rh["id"])
            results.append(rh)
            if len(results) >= limit:
                return results

    # 2. FTS5 search over card names & rules text
    fts_hits = _fts_search(conn, query, where_sql, tuple(params), limit=limit, min_strict=3, authority_boost=False)
    for h in fts_hits:
        if h["id"] not in seen:
            seen.add(h["id"])
            results.append(h)
            if len(results) >= limit:
                break

    # Prefer active (non-superseded) cards when ranking closely
    results.sort(key=lambda r: (r["removed"], r.get("score", 0.0)))
    return results[:limit]


# Thunder's Edge rule cards, by the words players use for their mechanic. Questions rarely use the
# card's title ("coexisting", not "Coexist"), and named cards can fill every slot in lookup_cards().
RULE_CARD_PATTERNS = {
    "Coexist": r"\bco-?exist|\bslumberstate\b|\bresearch team\b",
    "Entropic Scar Anomaly": r"\bentropic scars?\b",
    "The Fracture Overview": r"\bfracture\b",
    "Other Fracture Rules/Notes": r"\bfracture\b",
    "Rules for placing Ingress Tokens": r"\bingress\b",
    "Neutral Units": r"\bneutral (?:units?|ships?|infantry|ground forces?|fighters?|mechs?|dreadnoughts?|cruisers?|destroyers?|carriers?)\b",
    "Thunder's Edge Expedition": r"\bexpeditions?\b",
    "Breakthroughs and Synergy": r"\b(?:breakthroughs?|synergy|synergies)\b",
}


# Discordant Stars factions and the forms players type. Checked against fold_text() output, lowercased.
_HOMEBREW_RE = re.compile(
    r"\bhomebrew\b|\bdis?cord[ae]nt stars?\b|(?<![a-z])(?:"
    r"shipwrights of axis|bentor|celdauri|cheiran|cymiae|dih-?\s?mohn|edyn|florzen|free systems compact|ghemina|ghoti|"
    r"gledge|ilyxum|kjalengard|berserkers? of \w+|kollecc|kolume|kortali|kyro|lanefir|li-?\s?zho|l'?tokk|khrask|"
    r"mirveda|mortheus|myko-?\s?mentori|nivyn|nokar|olradin|rhodun|roh'?\s?dhna|tnelis|vaden|vaylerian|veldyr"
    r")(?![a-z])"
)


def mentions_homebrew(conn: sqlite3.Connection, query: str) -> bool:
    """True if the question names Discordant Stars, one of its factions, or a card only it has."""
    q = fold_text(query).lower()
    if _HOMEBREW_RE.search(q):
        return True
    # Only names of two or more words: "Glory" or "Corsair" alone could mean anything
    titles = [r[0] for r in conn.execute(
        "SELECT DISTINCT title FROM chunks WHERE kind = 'card_text' AND scope = 'homebrew' AND instr(trim(title), ' ') > 0")]
    for title in titles:
        t = fold_text(title).lower().strip()
        if len(t) < 8 or not re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", q):
            continue
        if not conn.execute(
            "SELECT 1 FROM chunks WHERE scope = 'official' AND instr(lower(title || ' ' || content), ?) LIMIT 1", (t,)
        ).fetchone():
            return True
    return False


MAX_TILE_CARDS = 90


def lookup_tiles(conn: sqlite3.Connection, query: str, scope: str = "official") -> list[dict]:
    """Return the planets on tiles named by number: "tile 97", or a draft slice such as "97,20,67,105,114"."""
    ids = re.findall(r"\btiles?\s*#?\s*(\d{1,3})\b", query, re.I)
    for run in re.findall(r"(?<![\d.])\d{1,3}(?:[ \t]*,[ \t]*\d{1,3}){2,}(?![\d.])", query):
        ids += re.findall(r"\d+", run)
    wanted = list(dict.fromkeys(str(int(i)) for i in ids))
    if not wanted:
        return []
    scope_sql = "scope IN ('official', 'homebrew')" if scope == "homebrew" else "scope = 'official'"
    by_tile: dict[str, list[dict]] = {}
    for r in conn.execute(
        f"SELECT * FROM chunks WHERE kind = 'card_text' AND section LIKE 'planets%' AND {scope_sql} ORDER BY id"
    ):
        m = re.search(r"\| Tile (\d+)\b", r["content"])
        if m:
            by_tile.setdefault(str(int(m.group(1))), []).append(_row_to_dict(r))
    return [r for i in wanted for r in by_tile.get(i, [])][:MAX_TILE_CARDS]


def lookup_rule_cards(conn: sqlite3.Connection, query: str) -> list[dict]:
    """Return the rule card of every Thunder's Edge mechanic the question mentions."""
    q = fold_text(query).lower()
    titles = {t.lower() for t, pat in RULE_CARD_PATTERNS.items() if re.search(pat, q)}
    if not titles:
        return []
    rows = conn.execute(
        "SELECT * FROM chunks WHERE kind = 'card_text' AND scope = 'official' AND removed = 0"
        " AND section LIKE 'rules%' ORDER BY id"
    ).fetchall()
    return [_row_to_dict(r) for r in rows if fold_text(r["title"]).lower() in titles]


# General rulings that a question or a card's wording calls for but the question's words don't lead to.
# Each applies when every condition matches: ("question", regex), ("card", regex on one retrieved card's
# name and text) or ("any", regex on either). The phrases find the passages.
_MOVES_BY_ABILITY = r"(?:\bcommit \(move\)|\b(?:may|can) (?:move|retreat|transport)\b|\bmove (?:all|any|up to|1|your)\b)"
LINKED_RULINGS = [
    # Something that isn't a unit using a unit ability is treated as one (designer ruling [9], and [6])
    ([("any", r"\bas if (?:it|they) were (?:a unit|units|(?:1|one) of your units)\b|\bmetali void armaments\b|\bproxima targeting\b|\bcustodia vigilia\b")],
     ("Unit Abilities imply Units?", "the game treats it as if a unit were using that ability")),
    # Anomaly movement rules apply to every unit, not only ships [4]
    ([("question", r"\brifts?\b|\bnebulae?\b|\bnebulas\b|\basteroids?\b|\bsupernovae?\b|\banomal(?:y|ies)\b"),
      ("card", _MOVES_BY_ABILITY + r"[^.;]*\b(?:units?|ground forces?|infantry|mechs?)\b|\bbenediction\b")],
     ("Any units moving into, through or out of anomalies",)),
    # Ships moved by an ability, not a tactical action, may transport units out of systems with your token [4]
    ([("question", r"\b(?:tokens?|locked|activated|transport\w*|carry|carries|pick(?:s|ing)? up|bring|grab|infantry|ground forces?|fighters?|mechs?)\b"),
      ("card", _MOVES_BY_ABILITY + r"[^.;]*\bships?\b")],
     ("only applicable during tactical actions",)),
    # Nothing left in reinforcements: remove a unit from the board and place it, undamaged [4]
    ([("question", r"\breinforcements?\b|\b(?:none|no|any|zero) (?:\w+ ){0,3}left\b|\b(?:no more|(?:run|ran|running|am|are|is|'m|'re) out of)\b|\ball (?:of )?(?:my|your|his|her|their|the)\b.*\b(?:on|out|in play|used)\b"),
      ("card", r"\b(?:places?|replaces?)\b[^.;]*\breinforcements\b")],
     ("remove and place",)),
    # An effect that ends a turn ends it at once, but "end of your turn" abilities still work [4, 6]
    ([("card", r"\bend (?:your|their|the|that player's) turn\b")],
     ("End of turn abilities can still be used", "if an effect ends a player's turn, they may still use")),
    # "A player" includes the player using the ability; only "another player" excludes them [2]
    ([("question", r"\b(?:on|target|targets|targeting|choose|chooses|pick|picks|affect|affects|for) (?:\w+ )?(?:myself|yourself|himself|herself|themsel(?:f|ves)|itself|my own|your own|his own|her own|their own)\b"),
      ("card", r"\b(?:a|any|1) player(?:'s)?\b")],
     ("only 'another player' excludes you",)),
    # "At the start of a combat" abilities, other than agents', need you to be in that combat [4]
    ([("question", r"\b(?:someone else's|somebody else's|other (?:players|people)(?:'s?)?|another player's|(?:2|two) (?:other|others)|between (?:other|others|two|2)|not (?:in|part of|involved in|participating in))\b"),
      ("question", r"\b(?:combats?|fights?|battles?|fighting)\b"),
      ("card", r"\bat the start of (?:a|the|any) (?:space |ground )?combat\b")],
     ("must be played during a combat you are participating in",)),
    # Thunder's Edge when no system is a legal place for it [6]
    ([("question", r"\bthunder'?s edge\b"),
      ("question", r"\b(?:no|nowhere|none|every|without|not any|isn't any|aren't any)\b[^.?!]*\b(?:systems?|tiles?|places?|spots?|where|legal|valid|eligible)\b|\bnowhere\b")],
     ("printed wormhole following the other restrictions",)),
    # Who counts as coexisting, and who as controlling the planet [9]
    ([("any", r"\bco-?exist"),
      ("question", r"\b(?:controls?|controlling|controller|owns?|owner|host|guest)\b")],
     ("Only the coexisting player counts themselves as controlling",)),
]


def _is_named(card: dict) -> bool:
    """True if lookup_cards() matched the card by name or by faction and role, not by loose word matches."""
    return card.get("score", 0) <= -90


def lookup_linked_rulings(conn: sqlite3.Connection, query: str, cards: list[dict]) -> list[dict]:
    """Return the general rulings that the question or the retrieved cards' wording calls for."""
    q = fold_text(query).lower()
    texts = [re.sub(r"\s+", " ", fold_text(f"{c['title']} {c['content']}")).lower() for c in cards if _is_named(c)]
    where = {"question": [q], "card": texts, "any": [q] + texts}
    found: dict[int, dict] = {}
    for conditions, phrases in LINKED_RULINGS:
        if not all(any(re.search(pattern, t) for t in where[place]) for place, pattern in conditions):
            continue
        for phrase in phrases:
            for r in conn.execute("SELECT * FROM chunks WHERE kind = 'primary_source' AND scope = 'official' ORDER BY id"):
                if phrase.lower() in re.sub(r"\s+", " ", fold_text(r["content"])).lower():
                    found.setdefault(r["id"], _row_to_dict(r))
    return list(found.values())


def search_proofs_by_card(conn: sqlite3.Connection, query: str, cards: list[dict], per_card: int = 5) -> list[dict]:
    """Find sourced notes that name the cards the question means, even if it says "Sardakk's commander".

    Only cards matched by name or by faction and role count, not loose word matches.
    """
    if not has_note_proofs(conn):
        return []
    _, tokens = extract_terms(query)
    out: dict[int, dict] = {}
    for card in cards:
        name = re.sub(r"[^A-Za-z0-9' -]+", " ", fold_text(card["title"])).strip()
        if not _is_named(card) or len(name) < 4:
            continue
        rows = conn.execute(
            "SELECT p.* FROM note_proofs_fts f JOIN note_proofs p ON p.id = f.rowid WHERE note_proofs_fts MATCH ?"
            " ORDER BY bm25(note_proofs_fts, 1.5, 1.0, 0.7)", (fts_quote(name),)).fetchall()
        # Among the notes naming the card, prefer those sharing most of the question's other words
        words = {t[:6] for t in tokens} - {w[:6] for w in name.lower().split()}
        scored = sorted(rows, key=lambda r: -sum(w in f"{r['title']} {r['note']} {r['proofs']}".lower() for w in words))
        # The same note can appear on several pages
        for r in list({r["note"]: r for r in reversed(scored)}.values())[::-1][:per_card]:
            out.setdefault(r["id"], {"title": r["title"], "note": r["note"], "proofs": json.loads(r["proofs"])})
    return list(out.values())


def search_site_notes(
    conn: sqlite3.Connection,
    query: str,
    scope: str = "official",
    limit: int = 8,
) -> list[dict]:
    """Search tirules2.com notes (is_proof=0, reference only).

    Strictly excludes homebrew_note rows when scope != 'homebrew'.
    """
    if scope == "homebrew":
        where_sql = "c.kind IN ('site_note', 'homebrew_note') AND c.scope IN ('official', 'homebrew')"
    else:
        where_sql = "c.kind = 'site_note' AND c.scope = 'official'"

    hits = _fts_search(conn, query, where_sql, (), limit=limit, min_strict=3, authority_boost=False)

    # On homebrew queries, ensure any directly matching homebrew note surfaces even if official notes fill top N
    if scope == "homebrew":
        hb_ids = {h["id"] for h in hits if h["kind"] == "homebrew_note"}
        if len(hb_ids) < 3:
            hb_hits = _fts_search(
                conn, query,
                "c.kind = 'homebrew_note' AND c.scope = 'homebrew'",
                (), limit=4, min_strict=2, authority_boost=False,
            )
            seen = {h["id"] for h in hits}
            for h in hb_hits:
                if h["id"] not in seen:
                    hits.append(h)
                    seen.add(h["id"])
    return hits


def has_note_proofs(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'note_proofs_fts'").fetchone())


def search_note_proofs(conn: sqlite3.Connection, queries: list[str], per_query: int = 4, limit: int = 14) -> list[dict]:
    """Find sourced site notes for several queries. Returns [{"title", "note", "proofs"}], best of each query first."""
    if not has_note_proofs(conn):
        return []  # corpus built before proofs were indexed
    ranked: list[list[int]] = []
    for q in queries:
        phrases, tokens = extract_terms(q)
        terms = list(dict.fromkeys(phrases + tokens))[:60]
        if terms:
            ranked.append([r[0] for r in conn.execute(
                "SELECT rowid FROM note_proofs_fts WHERE note_proofs_fts MATCH ? ORDER BY bm25(note_proofs_fts, 1.5, 1.0, 0.7) LIMIT ?",
                (" OR ".join(fts_quote(t) for t in terms), per_query),
            )])
    order = dict.fromkeys(ids[i] for i in range(per_query) for ids in ranked if i < len(ids))
    out = []
    for nid in list(order)[:limit]:
        r = conn.execute("SELECT title, note, proofs FROM note_proofs WHERE id = ?", (nid,)).fetchone()
        out.append({"title": r["title"], "note": r["note"], "proofs": json.loads(r["proofs"])})
    return out


def get_chunks(conn: sqlite3.Connection, ids: list[int]) -> list[dict]:
    rows = {r["id"]: _row_to_dict(r) for r in conn.execute(
        f"SELECT * FROM chunks WHERE id IN ({','.join('?' * len(ids))})", ids)}
    return [rows[i] for i in ids if i in rows]


def get_chunk_context(conn: sqlite3.Connection, chunk_id: int, scope: str = "official", window: int = 1) -> list[dict]:
    """Return a chunk and its adjacent chunks from the same (source_id, title)."""
    scope_sql = "scope IN ('official', 'homebrew')" if scope == "homebrew" else "scope = 'official'"
    row = conn.execute(
        f"SELECT source_id, title, chunk_index FROM chunks WHERE id = ? AND {scope_sql}",
        (int(chunk_id),),
    ).fetchone()
    if not row:
        return []
    rows = conn.execute(
        f"""
        SELECT id, kind, scope, is_proof, source_id, source_name, authority_rank,
               title, section, url, citations, removed, chunk_index, content
        FROM chunks
        WHERE source_id = ? AND title = ? AND {scope_sql}
          AND chunk_index BETWEEN ? AND ?
        ORDER BY chunk_index ASC
        """,
        (row["source_id"], row["title"], row["chunk_index"] - window, row["chunk_index"] + window),
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def corpus_meta(conn: sqlite3.Connection) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}


CARD_CATEGORY_LABELS = {
    "abilities": "Faction Ability",
    "action_cards": "Action Card",
    "agendas": "Agenda",
    "attachments": "Attachment",
    "breakthroughs": "Breakthrough",
    "explores": "Exploration",
    "factions": "Faction",
    "galactic_events": "Galactic Event",
    "genericcards": "Component",
    "leaders": "Leader",
    "ocean_cards": "Ocean Card",
    "planets": "Planet",
    "promissory_notes": "Promissory Note",
    "public_objectives": "Public Objective",
    "relics": "Relic",
    "rules": "Rule Card",
    "secret_objectives": "Secret Objective",
    "strategy_cards": "Strategy Card",
    "technologies": "Technology",
    "units": "Unit",
}


def _parse_card_section(section: str) -> tuple[str, str, str]:
    parts = [p.strip() for p in str(section or "").split("|")]
    category = parts[0] if len(parts) > 0 else ""
    era = parts[1] if len(parts) > 1 else ""
    faction = parts[2] if len(parts) > 2 else ""
    return category, era, faction


def list_all_cards(conn: sqlite3.Connection, scope: str = "all") -> list[dict]:
    """Return all stored card_text records from corpus.sqlite with full verbatim text.

    scope: 'official', 'homebrew', or 'all' (official + homebrew).
    """
    if scope == "official":
        scope_sql = "scope = 'official'"
    elif scope == "homebrew":
        scope_sql = "scope = 'homebrew'"
    else:
        scope_sql = "scope IN ('official', 'homebrew')"
    rows = conn.execute(
        f"""
        SELECT id, scope, is_proof, source_id, title, section, citations, removed, content
        FROM chunks
        WHERE kind = 'card_text' AND {scope_sql}
        ORDER BY scope ASC, section ASC, title ASC
        """
    ).fetchall()
    out = []
    for r in rows:
        category, era, faction = _parse_card_section(r["section"])
        out.append({
            "id": r["id"],
            "name": r["title"],
            "category": category,
            "era": era,
            "faction": faction,
            "scope": r["scope"],
            "source_key": r["citations"],
            "superseded": bool(r["removed"]),
            "text": r["content"],
        })
    return out


def load_card_index(conn: sqlite3.Connection, scope: str = "all") -> list[dict]:
    """Load lightweight card metadata for fast Discord autocomplete (omits full text)."""
    if scope == "official":
        scope_sql = "scope = 'official'"
    elif scope == "homebrew":
        scope_sql = "scope = 'homebrew'"
    else:
        scope_sql = "scope IN ('official', 'homebrew')"
    rows = conn.execute(
        f"""
        SELECT id, scope, title, section, removed
        FROM chunks
        WHERE kind = 'card_text' AND {scope_sql}
        ORDER BY removed ASC, scope DESC, title ASC
        """
    ).fetchall()
    index: list[dict] = []
    for r in rows:
        name = str(r["title"] or "")
        category, era, faction = _parse_card_section(r["section"])
        name_folded = fold_text(name).lower().strip()
        cat_label = CARD_CATEGORY_LABELS.get(category, category.replace("_", " "))
        blob_parts = [name_folded, cat_label.lower(), category.replace("_", " ").lower(), faction.lower(), era.lower()]
        search_blob = fold_text(" ".join(p for p in blob_parts if p)).lower()
        index.append({
            "id": int(r["id"]),
            "name": name,
            "name_folded": name_folded,
            "category": category,
            "era": era,
            "faction": faction,
            "scope": r["scope"],
            "superseded": bool(r["removed"]),
            "search_blob": search_blob,
        })
    return index


def autocomplete_cards(
    index_or_conn: list[dict] | sqlite3.Connection,
    query: str,
    *,
    scope: str = "official",
    limit: int = 25,
) -> list[dict]:
    """Rank cards for Discord autocomplete. Strictly excludes homebrew unless scope == 'homebrew'."""
    eff_scope = "homebrew" if scope == "homebrew" else "official"
    eff_limit = min(max(1, int(limit)), 25)
    if isinstance(index_or_conn, sqlite3.Connection):
        load_scope = "all" if eff_scope == "homebrew" else "official"
        cards = load_card_index(index_or_conn, scope=load_scope)
    else:
        cards = [c for c in index_or_conn if eff_scope == "homebrew" or c.get("scope") == "official"]

    q = fold_text(str(query or "")).lower().strip()
    if not q:
        cards_sorted = sorted(
            cards,
            key=lambda c: (bool(c.get("superseded")), c.get("scope") != "official", c.get("name_folded") or ""),
        )
        return cards_sorted[:eff_limit]

    q_tokens = [t for t in re.split(r"[\s\-_]+", q) if t]
    scored: list[tuple] = []
    for c in cards:
        nf = c.get("name_folded") or fold_text(c.get("name") or "").lower().strip()
        words = [w for w in re.split(r"[^a-z0-9]+", nf) if w]
        blob = c.get("search_blob") or nf
        blob_norm = re.sub(r"[^a-z0-9]+", " ", blob)
        tier: int | None = None

        if nf == q:
            tier = 0
        elif nf.startswith(q):
            tier = 1
        elif any(w.startswith(q) for w in words):
            tier = 2
        elif q in nf:
            tier = 3
        elif q_tokens and all(tok in blob or tok in blob_norm for tok in q_tokens):
            tier = 4

        if tier is not None:
            scored.append((
                tier,
                bool(c.get("superseded")),
                c.get("scope") != "official",
                len(nf),
                nf,
                c,
            ))

    scored.sort(key=lambda item: item[:5])
    return [item[5] for item in scored[:eff_limit]]


def get_card_by_id(conn: sqlite3.Connection, card_id: int, *, scope: str = "official") -> dict | None:
    """Fetch a single card_text record by ID. Strictly enforces official isolation unless scope == 'homebrew'."""
    eff_scope = "homebrew" if scope == "homebrew" else "official"
    scope_sql = "scope IN ('official', 'homebrew')" if eff_scope == "homebrew" else "scope = 'official'"
    row = conn.execute(
        f"""
        SELECT id, scope, is_proof, source_id, title, section, citations, removed, content
        FROM chunks
        WHERE kind = 'card_text' AND id = ? AND {scope_sql}
        LIMIT 1
        """,
        (int(card_id),),
    ).fetchone()
    if not row:
        return None
    category, era, faction = _parse_card_section(row["section"])
    return {
        "id": int(row["id"]),
        "name": row["title"],
        "category": category,
        "era": era,
        "faction": faction,
        "scope": row["scope"],
        "source_key": row["citations"],
        "superseded": bool(row["removed"]),
        "text": row["content"],
    }


def resolve_card(conn: sqlite3.Connection, query_or_id: str, *, scope: str = "official") -> dict | None:
    """Resolve a card from an autocomplete ID string, card name query, or rules-text snippet."""
    eff_scope = "homebrew" if scope == "homebrew" else "official"
    raw = str(query_or_id or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return get_card_by_id(conn, int(raw), scope=eff_scope)
    ac_hits = autocomplete_cards(conn, raw, scope=eff_scope, limit=1)
    if ac_hits:
        card = get_card_by_id(conn, int(ac_hits[0]["id"]), scope=eff_scope)
        if card is not None:
            return card
    fts_hits = lookup_cards(conn, raw, scope=eff_scope, limit=1)
    if fts_hits:
        return get_card_by_id(conn, int(fts_hits[0]["id"]), scope=eff_scope)
    return None

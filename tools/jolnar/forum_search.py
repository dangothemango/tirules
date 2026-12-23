#!/usr/bin/env python3
"""Live BoardGameGeek (BGG) forum thread discovery and retrieval helper.

Used by Jol-Nar Rules Bot Phase 2 (when local primary sources leave uncertainty):
  1. Discover relevant TI4 BGG threads via Brave Search API.
  2. Fetch full thread posts via BGG XML API2 (with Bearer token auth).
  3. Clean HTML/BBCode/nested quotes, prioritize OP + known designer posts +
     substantive/upvoted replies, and format excerpts for Phase 2 grounding.

Pure Python stdlib (zero third-party dependencies). Optional boto3/AWS CLI fallback
only in CLI main() for local smoke testing.

Usage:
    python3 tools/jolnar/forum_search.py "entropic scar space cannon"
"""
import argparse
import gzip
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
BGG_THREAD_URL = "https://boardgamegeek.com/xmlapi2/thread"
USER_AGENT = "tirules2-jolnar-bot/1.0 (https://tirules2.com)"
KNOWN_DESIGNER_USERNAMES = frozenset({"danebeltrami", "ffgdane", "fantasyflightgames"})

MAX_POST_CHARS = 900
MAX_THREAD_CHARS = 3500
MAX_POSTS_PER_THREAD = 6

_BRAVE_KEY_PARAM = os.environ.get("BRAVE_KEY_PARAM", "/tirules/jolnar/brave-api-key")
_BGG_TOKEN_PARAM = os.environ.get("BGG_TOKEN_PARAM", "/tirules/jolnar/bgg-api-token")

_SEARCH_OPERATOR_RE = re.compile(r"(?:^|\s)-(?:site|inurl):\S+", re.I)
_TI_PREFIX_RE = re.compile(
    r"^\s*(?:twilight\s+imperium(?:\s*(?:4th\s+edition|fourth\s+edition|4e|4|iv))?|ti4|ti\s*4)\b[\s:\-]*",
    re.I,
)
_BGG_THREAD_URL_RE = re.compile(r"https?://(?:www\.)?boardgamegeek\.com/thread/(\d+)\b", re.I)
_BLOCKQUOTE_RE = re.compile(r"<blockquote\b[^>]*>.*?</blockquote>", re.I | re.S)
_BBCODE_QUOTE_OPEN_RE = re.compile(r"\[quote(?:=[^\]]*)?\]", re.I)
_BBCODE_QUOTE_CLOSE_RE = re.compile(r"\[/quote\]", re.I)
_BR_OR_P_RE = re.compile(r"<\s*(?:br\s*/?|/?p(?:\s+[^>]*)?|/?div(?:\s+[^>]*)?)\s*>", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BBCODE_TAG_RE = re.compile(r"\[/?[a-z*][^\]]*\]", re.I)
_RULES_CITE_RE = re.compile(
    r"\b(?:lrr|living\s+rules|rulebook|rules\s+reference|codex|faq|dane|errata|"
    r"thunder'?s\s+edge|\d+\.\d+[a-z]?|timing\s+window|raw)\b",
    re.I,
)


def _build_bgg_query(question: str, suggested_queries: list[str] | None = None) -> str:
    """Build a focused Brave Search query targeting BGG TI4 threads (<= 260 chars)."""
    candidate = ""
    if suggested_queries:
        for q in suggested_queries:
            cleaned = _SEARCH_OPERATOR_RE.sub(" ", str(q or "")).strip()
            cleaned = re.sub(r"\s+", " ", cleaned)
            if cleaned:
                candidate = cleaned
                break
    if not candidate:
        candidate = _SEARCH_OPERATOR_RE.sub(" ", str(question or "")[:120]).strip()
        candidate = re.sub(r"\s+", " ", candidate)

    # Strip redundant TI4 prefix (we add the canonical quoted phrase below)
    terms = _TI_PREFIX_RE.sub("", candidate).strip(" \t\r\n?.,;:")
    if not terms:
        terms = candidate.strip(" \t\r\n?.,;:")
    terms = re.sub(r"\s+", " ", terms)

    prefix = 'site:boardgamegeek.com/thread "twilight imperium"'
    if not terms:
        return prefix
    query = f"{prefix} {terms}"
    if len(query) <= 260:
        return query
    budget = 260 - len(prefix) - 1
    clipped = terms[:budget]
    sp = clipped.rfind(" ")
    if sp > 20:
        clipped = clipped[:sp]
    return f"{prefix} {clipped.rstrip()}"


def _read_http_body(resp) -> bytes:
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    return raw


def search_bgg_threads(
    query: str,
    brave_api_key: str,
    *,
    limit: int = 3,
    timeout: int = 6,
) -> list[dict]:
    """Search Brave Search API for BoardGameGeek thread URLs and deduplicate by thread_id."""
    key = str(brave_api_key or "").strip()
    q = str(query or "").strip()
    max_results = max(0, int(limit))
    if not key or not q or max_results == 0:
        return []

    params = urllib.parse.urlencode({"q": q, "count": 8})
    url = f"{BRAVE_SEARCH_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "X-Subscription-Token": key,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(_read_http_body(resp).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        sys.stderr.write(f"[jolnar-forum] Brave Search HTTP {e.code}\n")
        return []
    except Exception as e:
        sys.stderr.write(f"[jolnar-forum] Brave Search error: {e}\n")
        return []

    results = ((data.get("web") or {}).get("results") or []) if isinstance(data, dict) else []
    seen_ids: set[str] = set()
    threads: list[dict] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("url") or "").strip()
        m = _BGG_THREAD_URL_RE.match(raw_url)
        if not m:
            continue
        tid = m.group(1)
        if tid in seen_ids:
            continue
        seen_ids.add(tid)
        title = html.unescape(str(item.get("title") or "")).strip()
        title = re.sub(r"\s*\|\s*BoardGameGeek\s*$", "", title, flags=re.I)
        title = re.sub(r"\s+", " ", title) or f"BGG Thread {tid}"
        snippet = _clean_bgg_body(str(item.get("description") or ""))[:400]
        threads.append({
            "thread_id": tid,
            "title": title,
            "url": f"https://boardgamegeek.com/thread/{tid}",
            "snippet": snippet,
        })
        if len(threads) >= max_results:
            break
    return threads


def _strip_bbcode_quotes(text: str) -> str:
    """Remove nested [quote=...]...[/quote] blocks cleanly."""
    if "[quote" not in text.lower():
        return text
    out: list[str] = []
    pos = 0
    depth = 0
    n = len(text)
    tokens: list[tuple[int, int, str]] = []
    for m in _BBCODE_QUOTE_OPEN_RE.finditer(text):
        tokens.append((m.start(), m.end(), "open"))
    for m in _BBCODE_QUOTE_CLOSE_RE.finditer(text):
        tokens.append((m.start(), m.end(), "close"))
    if not tokens:
        return text
    tokens.sort(key=lambda t: t[0])
    for start, end, kind in tokens:
        if start < pos:
            continue
        if depth == 0:
            out.append(text[pos:start])
        if kind == "open":
            depth += 1
        elif depth > 0:
            depth -= 1
        pos = end
    if depth == 0 and pos < n:
        out.append(text[pos:])
    return " ".join(out)


def _strip_html_blockquotes(text: str) -> str:
    """Iteratively remove nested <blockquote>...</blockquote> elements."""
    prev = text
    for _ in range(6):
        nxt = _BLOCKQUOTE_RE.sub(" ", prev)
        if nxt == prev:
            break
        prev = nxt
    return prev


def _clean_bgg_body(raw_html: str) -> str:
    """Convert raw BGG article HTML/BBCode into clean plain text without quoted replies."""
    s = html.unescape(str(raw_html or ""))
    s = _strip_html_blockquotes(s)
    s = _strip_bbcode_quotes(s)
    s = _BR_OR_P_RE.sub("\n", s)
    s = _HTML_TAG_RE.sub("", s)
    s = _BBCODE_TAG_RE.sub("", s)
    s = html.unescape(s)
    lines = []
    for raw_ln in s.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        ln = re.sub(r"[ \t\f\v]+", " ", raw_ln).strip()
        if ln:
            lines.append(ln)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _clamp_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    budget = max(1, max_chars - 1)
    cut = text[:budget]
    sp = max(cut.rfind("\n"), cut.rfind(" "))
    if sp > int(max_chars * 0.5):
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "\u2026"


def _post_score(post: dict, idx: int, total: int) -> float:
    body = post["body"]
    thumbs = post["thumbs"]
    score = thumbs * 3.0
    if _RULES_CITE_RE.search(body):
        score += 2.5
    if 60 <= len(body) <= 750:
        score += 1.5
    elif len(body) < 25:
        score -= 3.0
    # Slight boost to early consensus replies and most recent wrap-up replies
    if idx <= 3:
        score += 1.0
    elif total > 4 and idx >= total - 2:
        score += 0.8
    return score


def parse_bgg_thread_xml(
    xml_text: str,
    thread_id: str,
    *,
    max_posts: int = MAX_POSTS_PER_THREAD,
) -> dict | None:
    """Parse a BGG XML API2 thread response and select OP, designer, and top replies."""
    raw = str(xml_text or "").strip()
    tid = str(thread_id or "").strip()
    if not raw or not tid:
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        sys.stderr.write(f"[jolnar-forum] BGG XML parse error ({tid}): {e}\n")
        return None

    subject = html.unescape((root.findtext("subject") or "").strip())
    subject = re.sub(r"\s+", " ", subject) or f"BGG Thread {tid}"

    articles_el = root.find("articles")
    raw_articles = list(articles_el.findall("article")) if articles_el is not None else []
    parsed_posts: list[dict] = []
    for idx, art in enumerate(raw_articles):
        aid = str(art.attrib.get("id") or "")
        username = str(art.attrib.get("username") or "unknown").strip()
        postdate = str(art.attrib.get("postdate") or "").strip()
        try:
            thumbs = int(art.attrib.get("thumbs") or "0")
        except ValueError:
            thumbs = 0
        body_raw = art.findtext("body") or ""
        body = _clean_bgg_body(body_raw)
        is_designer = username.lower() in KNOWN_DESIGNER_USERNAMES
        if not body and idx > 0 and not is_designer:
            continue
        parsed_posts.append({
            "idx": idx,
            "id": aid,
            "username": username,
            "postdate": postdate,
            "thumbs": thumbs,
            "is_designer": is_designer,
            "is_op": idx == 0,
            "body": _clamp_text(body, MAX_POST_CHARS),
        })

    try:
        attr_count = int(root.attrib.get("numarticles") or "0")
    except ValueError:
        attr_count = 0
    num_articles = max(attr_count, len(raw_articles))

    if not parsed_posts:
        return {
            "thread_id": tid,
            "title": subject,
            "url": f"https://boardgamegeek.com/thread/{tid}",
            "num_articles": num_articles,
            "has_designer_post": False,
            "posts": [],
        }

    # Select OP + all known designer posts first, then fill remaining slots with best replies.
    selected_indices: set[int] = set()
    selected: list[dict] = []

    def _add(p: dict) -> None:
        if p["idx"] not in selected_indices:
            selected_indices.add(p["idx"])
            selected.append(p)

    # Always keep OP
    if parsed_posts[0]["is_op"]:
        _add(parsed_posts[0])
    # Always keep verified designer posts
    for p in parsed_posts:
        if p["is_designer"]:
            _add(p)

    limit = max(1, int(max_posts))
    remaining = [p for p in parsed_posts if p["idx"] not in selected_indices]
    if len(selected) < limit and remaining:
        total = len(raw_articles)
        ranked = sorted(
            remaining,
            key=lambda p: (-_post_score(p, p["idx"], total), p["idx"]),
        )
        # Prefer balancing an early reply and a late reply when multiple slots exist
        slots = limit - len(selected)
        picks: list[dict] = []
        if slots >= 2 and len(ranked) >= 2:
            early = [p for p in ranked if p["idx"] < total / 2]
            late = [p for p in ranked if p["idx"] >= total / 2]
            if early:
                picks.append(early[0])
            if late and late[0]["idx"] not in {x["idx"] for x in picks}:
                picks.append(late[0])
        picked_ids = {x["idx"] for x in picks}
        for p in ranked:
            if len(picks) >= slots:
                break
            if p["idx"] not in picked_ids:
                picks.append(p)
                picked_ids.add(p["idx"])
        for p in picks:
            _add(p)

    # Keep chronological order for readability
    selected.sort(key=lambda p: p["idx"])

    # Enforce per-thread character budget (keep OP and designer posts intact first)
    total_chars = 0
    final_posts: list[dict] = []
    for p in selected:
        p_out = {
            "id": p["id"],
            "username": p["username"],
            "postdate": p["postdate"],
            "thumbs": p["thumbs"],
            "is_designer": p["is_designer"],
            "is_op": p["is_op"],
            "body": p["body"],
        }
        remaining_budget = MAX_THREAD_CHARS - total_chars
        if remaining_budget <= 0:
            if p_out["is_designer"] and len(p_out["body"]) > 200:
                p_out["body"] = _clamp_text(p_out["body"], 200)
                final_posts.append(p_out)
                total_chars += len(p_out["body"])
            continue
        if len(p_out["body"]) > remaining_budget:
            if remaining_budget < 80 and not (p_out["is_op"] or p_out["is_designer"]):
                continue
            p_out["body"] = _clamp_text(p_out["body"], remaining_budget)
        total_chars += len(p_out["body"])
        final_posts.append(p_out)

    has_designer = any(p["is_designer"] for p in final_posts)
    return {
        "thread_id": tid,
        "title": subject,
        "url": f"https://boardgamegeek.com/thread/{tid}",
        "num_articles": num_articles,
        "has_designer_post": has_designer,
        "posts": final_posts,
    }


def _fetch_bgg_thread_with_status(
    thread_id: str,
    bgg_token: str,
    *,
    timeout: int = 10,
    cache_get=None,
    cache_put=None,
) -> tuple[dict | None, bool]:
    """Return (parsed_thread_or_none, was_cache_hit)."""
    tid = str(thread_id or "").strip()
    if not tid or not tid.isdigit():
        return None, False

    if cache_get is not None:
        try:
            cached = cache_get(tid)
            if isinstance(cached, dict) and cached.get("thread_id"):
                return cached, True
        except Exception as e:
            sys.stderr.write(f"[jolnar-forum] Cache get error ({tid}): {e}\n")

    token = str(bgg_token or "").strip()
    if not token:
        return None, False

    url = f"{BGG_THREAD_URL}?id={urllib.parse.quote(tid)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": USER_AGENT,
        "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
    }

    xml_text = ""
    for attempt in range(2):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 202:
                    if attempt == 0:
                        time.sleep(1.0)
                        continue
                    return None, False
                xml_text = _read_http_body(resp).decode("utf-8", errors="replace")
                break
        except urllib.error.HTTPError as e:
            if e.code == 202 and attempt == 0:
                time.sleep(1.0)
                continue
            if e.code == 429:
                sys.stderr.write(f"[jolnar-forum] BGG API rate limited (429) for thread {tid}\n")
                return None, False
            sys.stderr.write(f"[jolnar-forum] BGG API HTTP {e.code} for thread {tid}\n")
            return None, False
        except Exception as e:
            sys.stderr.write(f"[jolnar-forum] BGG API error for thread {tid}: {e}\n")
            return None, False

    parsed = parse_bgg_thread_xml(xml_text, tid)
    if parsed is not None and cache_put is not None:
        try:
            cache_put(tid, parsed)
        except Exception as e:
            sys.stderr.write(f"[jolnar-forum] Cache put error ({tid}): {e}\n")
    return parsed, False


def fetch_bgg_thread(
    thread_id: str,
    bgg_token: str,
    *,
    timeout: int = 10,
    cache_get=None,
    cache_put=None,
) -> dict | None:
    """Fetch and parse a BGG thread via XML API2 with optional cache callbacks."""
    parsed, _ = _fetch_bgg_thread_with_status(
        thread_id,
        bgg_token,
        timeout=timeout,
        cache_get=cache_get,
        cache_put=cache_put,
    )
    return parsed


def gather_bgg_forum_context(
    question: str,
    suggested_queries: list[str] | None = None,
    *,
    brave_api_key: str = "",
    bgg_token: str = "",
    max_threads: int = 3,
    cache_get=None,
    cache_put=None,
) -> tuple[list[dict], list[dict]]:
    """Discover relevant BGG threads via Brave and fetch posts via BGG XML API2.

    Returns (threads, forum_sources) where forum_sources is a list of
    {"title": f"BGG: {title}", "url": url} dicts suitable for web_sources.
    """
    b_key = str(brave_api_key or "").strip()
    if not b_key:
        return [], []

    limit = min(max(0, int(max_threads)), 3)
    if limit == 0:
        return [], []

    query = _build_bgg_query(question, suggested_queries=suggested_queries)
    hits = search_bgg_threads(query, b_key, limit=limit)
    if not hits:
        return [], []

    token = str(bgg_token or "").strip()
    threads: list[dict] = []
    sources: list[dict] = []
    prev_was_http = False

    for hit in hits:
        tid = hit["thread_id"]
        fetched = None
        from_cache = False
        if token or cache_get is not None:
            if prev_was_http and token:
                time.sleep(0.5)
            fetched, from_cache = _fetch_bgg_thread_with_status(
                tid,
                token,
                cache_get=cache_get,
                cache_put=cache_put,
            )
            prev_was_http = bool(token and not from_cache)

        if fetched is not None:
            entry = dict(fetched)
            entry["snippet"] = hit.get("snippet", "")
            entry["fetched"] = True
            threads.append(entry)
            sources.append({"title": f"BGG: {entry['title']}", "url": entry["url"]})
        else:
            threads.append({
                "thread_id": tid,
                "title": hit["title"],
                "url": hit["url"],
                "num_articles": 0,
                "has_designer_post": False,
                "posts": [],
                "snippet": hit.get("snippet", ""),
                "fetched": False,
            })
            sources.append({"title": f"BGG: {hit['title']}", "url": hit["url"]})

    return threads, sources


def format_bgg_threads_block(threads: list[dict]) -> str:
    """Format retrieved BGG threads into a clean prompt block for Phase 2 grounding."""
    if not threads:
        return "(none retrieved)"
    blocks: list[str] = []
    for t in threads:
        title = str(t.get("title") or f"BGG Thread {t.get('thread_id', '')}")
        url = str(t.get("url") or "")
        num_articles = int(t.get("num_articles") or 0)
        posts = t.get("posts") or []
        designer_note = " [CONTAINS KNOWN DESIGNER POST]" if t.get("has_designer_post") else ""
        header = f"THREAD: {title}{designer_note}\nURL: {url}"
        if num_articles:
            header += f"\nPosts in thread: {num_articles}"

        if posts:
            lines = [header]
            for p in posts:
                tags = []
                if p.get("is_op"):
                    tags.append("OP")
                if p.get("is_designer"):
                    tags.append("DESIGNER")
                tag_str = f" [{' / '.join(tags)}]" if tags else ""
                user = p.get("username") or "unknown"
                date = (p.get("postdate") or "")[:10]
                thumbs = int(p.get("thumbs") or 0)
                meta = f"{user}{tag_str}"
                if date:
                    meta += f" | {date}"
                if thumbs:
                    meta += f" | {thumbs} thumbs"
                body = str(p.get("body") or "").strip()
                lines.append(f"  - {meta}:\n    {body.replace(chr(10), chr(10) + '    ')}")
            blocks.append("\n".join(lines))
        else:
            snippet = str(t.get("snippet") or "(no snippet available)").strip()
            blocks.append(f"{header}\n(Full thread unavailable — search snippet only)\nSnippet: {snippet}")

    return "\n\n---\n\n".join(blocks)


def _resolve_cli_secret(env_var: str, param_name: str, region: str = "us-east-1") -> str:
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
                    aws_bin,
                    "ssm",
                    "get-parameter",
                    "--name",
                    param_name,
                    "--with-decryption",
                    "--region",
                    region,
                    "--query",
                    "Parameter.Value",
                    "--output",
                    "text",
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
    ap = argparse.ArgumentParser(description="Search and fetch TI4 BoardGameGeek forum threads.")
    ap.add_argument("query", help="Rules question or search terms")
    ap.add_argument("--max-threads", type=int, default=3, help="Max BGG threads to fetch (1-3)")
    ap.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    ap.add_argument("--json", action="store_true", help="Output raw JSON")
    args = ap.parse_args()

    brave_key = _resolve_cli_secret("BRAVE_API_KEY", _BRAVE_KEY_PARAM, region=args.region)
    bgg_token = _resolve_cli_secret("BGG_API_TOKEN", _BGG_TOKEN_PARAM, region=args.region)
    if not brave_key:
        print(f"Error: BRAVE_API_KEY not set and {_BRAVE_KEY_PARAM} unavailable.", file=sys.stderr)
        return 1

    built_query = _build_bgg_query(args.query)
    if not args.json:
        print(f"Brave query: {built_query}")
        print(f"BGG token: {'configured' if bgg_token else 'not configured (snippet-only fallback)'}\n")

    threads, sources = gather_bgg_forum_context(
        args.query,
        brave_api_key=brave_key,
        bgg_token=bgg_token,
        max_threads=args.max_threads,
    )
    if args.json:
        print(json.dumps({"query": built_query, "threads": threads, "sources": sources}, ensure_ascii=False, indent=2))
    else:
        print(f"Retrieved {len(threads)} thread(s):\n")
        print(format_bgg_threads_block(threads))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

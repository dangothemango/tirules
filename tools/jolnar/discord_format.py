#!/usr/bin/env python3
"""Pure-stdlib Discord API v10 Embed, overflow splitter, and button formatter for Jol-Nar Rules Bot.

Zero third-party dependencies so it can be imported cleanly by both Discord Lambda handlers
and local tests/CLI tools.

CLI preview (reads `bot.py --json` output from stdin):
    python3 tools/jolnar/bot.py "Can PDS shoot through an entropic scar?" --json \
        | python3 tools/jolnar/discord_format.py --share-id abcdefghijklmnopqrstuv \
            --log-id "log#2026-12-22T23:00:00Z#0123456789abcdef"
"""
import argparse
import json
import os
import re
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
import retrieval

# Discord API v10 embed & component limits
EMBED_TITLE_MAX = 256
EMBED_DESC_MAX = 4096
EMBED_FIELD_NAME_MAX = 256
EMBED_FIELD_VALUE_MAX = 1024
EMBED_FOOTER_MAX = 2048
EMBED_TOTAL_MAX = 6000
EMBED_MAX_FIELDS = 25
EMBED_MAX_PER_MESSAGE = 10
CUSTOM_ID_MAX = 100
FLAG_EPHEMERAL = 1 << 6  # 64

COLOR_CONFIDENCE = {
    "high": 0x2E7D32,    # green
    "medium": 0xED6C02,  # amber
    "low": 0xC62828,     # red
}
COLOR_DEFAULT = 0x546E7A
COLOR_ERROR = 0xC62828
COLOR_INFO = 0x1565C0

AUTOCOMPLETE_MAX_CHOICES = 25
AUTOCOMPLETE_NAME_MAX = 100
AUTOCOMPLETE_VALUE_MAX = 100

COLOR_CARD_OFFICIAL = 0x1565C0
COLOR_CARD_HOMEBREW = 0x6A1B9A
COLOR_CARD_SUPERSEDED = 0x757575

EMBED_AUTHOR_MAX = 256

_TECH_COLOR_META = {
    "BIOTIC": ("\U0001f7e2 Biotic", "\U0001f7e2", 0x2E7D32),
    "PROPULSION": ("\U0001f535 Propulsion", "\U0001f535", 0x1565C0),
    "CYBERNETIC": ("\U0001f7e1 Cybernetic", "\U0001f7e1", 0xD4A017),
    "WARFARE": ("\U0001f534 Warfare", "\U0001f534", 0xC62828),
    "UNITUPGRADE": ("\u2699\ufe0f Unit Upgrade", "\u2699\ufe0f", 0x455A64),
    "UNIT UPGRADE": ("\u2699\ufe0f Unit Upgrade", "\u2699\ufe0f", 0x455A64),
}

_PREREQ_DOT = {
    "G": "\U0001f7e2",
    "B": "\U0001f535",
    "Y": "\U0001f7e1",
    "R": "\U0001f534",
}

_CATEGORY_COLORS = {
    "action_cards": 0xE67E22,
    "agendas": 0x5C6BC0,
    "public_objectives": 0xF9A825,
    "secret_objectives": 0xAD1457,
    "relics": 0x00897B,
    "explores": 0xB8860B,
    "attachments": 0xB8860B,
    "strategy_cards": 0x1E88E5,
    "units": 0x455A64,
    "planets": 0x2E7D32,
    "ocean_cards": 0x00838F,
    "promissory_notes": 0x0277BD,
    "abilities": 0x0277BD,
    "leaders": 0x0277BD,
    "factions": 0x0277BD,
    "breakthroughs": 0x0277BD,
    "galactic_events": 0x6D4C41,
    "rules": 0x546E7A,
    "genericcards": 0x546E7A,
}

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

_RAG_HEADER_RE = re.compile(r"^\[([^\]]+)\]\s*([^:]+):\s*(.*)$")
_FACTION_SLUG_RE = re.compile(r"\s*\([a-z0-9_-]{2,24}\)\s*$")
_UNIT_STAT_SKIP = {"ship", "structure", "ground force"}

CARD_CATEGORY_PAGES = {
    "action_cards": "https://tirules2.com/C_action_cards",
    "agendas": "https://tirules2.com/C_agendas",
    "breakthroughs": "https://tirules2.com/R_breakthroughs",
    "explores": "https://tirules2.com/C_exploration_cards",
    "galactic_events": "https://tirules2.com/C_events",
    "leaders": "https://tirules2.com/R_leaders",
    "promissory_notes": "https://tirules2.com/C_promissory_notes",
    "public_objectives": "https://tirules2.com/C_objectives",
    "relics": "https://tirules2.com/C_relics",
    "secret_objectives": "https://tirules2.com/C_objectives",
    "strategy_cards": "https://tirules2.com/R_strategy_card",
    "technologies": "https://tirules2.com/C_technology",
    "units": "https://tirules2.com/C_units",
}


def truncate_text(text: str, max_len: int) -> str:
    """Flatten excess whitespace and truncate cleanly to <= max_len with ellipsis."""
    if max_len <= 0:
        return ""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= max_len:
        return s
    if max_len == 1:
        return "\u2026"
    window = s[: max_len - 1]
    ws = window.rfind(" ")
    if ws >= int(max_len * 0.5):
        clipped = window[:ws]
    else:
        clipped = window
    clipped = clipped.rstrip(" ,;:-")
    return (clipped + "\u2026")[:max_len]


def escape_md_link_url(url: str) -> str:
    """Sanitize a URL for safe use inside Discord Markdown [label](url) links."""
    s = str(url or "").strip().replace("<", "").replace(">", "")
    s = s.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
    return s


def escape_md_link_label(label: str, max_len: int = 120) -> str:
    """Sanitize and truncate a Markdown link label so brackets/newlines cannot break links."""
    s = str(label or "").replace("[", "(").replace("]", ")")
    return truncate_text(s, max_len)


def embed_char_count(embed: dict) -> int:
    """Compute Discord's exact total character count for an embed object."""
    total = len(str(embed.get("title") or ""))
    total += len(str(embed.get("description") or ""))
    footer = embed.get("footer") or {}
    if isinstance(footer, dict):
        total += len(str(footer.get("text") or ""))
    author = embed.get("author") or {}
    if isinstance(author, dict):
        total += len(str(author.get("name") or ""))
    for f in embed.get("fields") or []:
        if isinstance(f, dict):
            total += len(str(f.get("name") or ""))
            total += len(str(f.get("value") or ""))
    return total


def split_text_chunks(text: str, max_len: int = EMBED_DESC_MAX) -> list[str]:
    """Split arbitrary text into chunks each <= max_len, preferring clean boundaries."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return []
    if max_len <= 0:
        return []
    if len(raw) <= max_len:
        return [raw]

    chunks: list[str] = []
    remaining = raw
    min_split = max(1, int(max_len * 0.4))

    while len(remaining) > max_len:
        window = remaining[:max_len]
        split_at = -1
        # Prefer paragraph break, then line break, then sentence end, then whitespace.
        for sep in ("\n\n", "\n"):
            idx = window.rfind(sep)
            if idx >= min_split:
                split_at = idx + len(sep)
                break
        if split_at == -1:
            best_sent = -1
            for m in re.finditer(r"[.!?](?:\s|$)", window):
                end_idx = m.start() + 1
                if end_idx >= min_split:
                    best_sent = end_idx
            if best_sent != -1:
                split_at = best_sent
        if split_at == -1:
            ws = window.rfind(" ")
            if ws >= min_split:
                split_at = ws + 1
            else:
                split_at = max_len

        piece = remaining[:split_at].rstrip()
        if not piece:
            piece = remaining[:max_len]
            split_at = max_len
        chunks.append(piece)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def split_lines_to_field_values(lines: list[str], max_len: int = EMBED_FIELD_VALUE_MAX) -> list[str]:
    """Pack bullet lines into embed field values, each strictly <= max_len."""
    if not lines or max_len <= 0:
        return []
    values: list[str] = []
    cur: list[str] = []
    cur_len = 0

    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line:
            continue
        if len(line) > max_len:
            line = truncate_text(line, max_len)
        add_len = len(line) if not cur else (cur_len + 1 + len(line))
        if cur and add_len > max_len:
            values.append("\n".join(cur))
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len = add_len

    if cur:
        values.append("\n".join(cur))
    return values


def build_share_url(share_id: str, scope: str = "official") -> str:
    """Build the full-answer deep link on tirules2.com or homebrew.tirules2.com."""
    sid = str(share_id or "").strip()
    if not sid:
        return ""
    host = "homebrew.tirules2.com" if scope == "homebrew" else "tirules2.com"
    return f"https://{host}/askjolnar?id={sid}"


def build_answer_components(
    log_id: str = "",
    share_url: str = "",
    *,
    vote_counts: dict | None = None,
) -> list[dict]:
    """Build Discord Action Row components: feedback buttons + Full Answer & Follow Up link."""
    buttons: list[dict] = []
    lid = str(log_id or "").strip()
    if lid and len(f"fb:down:{lid}") <= CUSTOM_ID_MAX:
        up_cnt = max(0, int((vote_counts or {}).get("up") or 0))
        down_cnt = max(0, int((vote_counts or {}).get("down") or 0))
        buttons.append({
            "type": 2,
            "style": 2,
            "emoji": {"name": "\U0001f44d"},
            "label": f"Helpful ({up_cnt})" if up_cnt > 0 else "Helpful",
            "custom_id": f"fb:up:{lid}",
        })
        buttons.append({
            "type": 2,
            "style": 2,
            "emoji": {"name": "\U0001f44e"},
            "label": f"Incorrect ({down_cnt})" if down_cnt > 0 else "Incorrect",
            "custom_id": f"fb:down:{lid}",
        })

    surl = str(share_url or "").strip()
    if surl:
        buttons.append({
            "type": 2,
            "style": 5,
            "label": "Full Answer & Follow Up",
            "url": surl,
        })

    if not buttons:
        return []
    return [{"type": 1, "components": buttons}]


def _clamp_field(field: dict) -> dict:
    return {
        "name": truncate_text(field.get("name") or "\u200b", EMBED_FIELD_NAME_MAX) or "\u200b",
        "value": truncate_text(field.get("value") or "\u200b", EMBED_FIELD_VALUE_MAX) if "\n" not in str(field.get("value") or "") and len(str(field.get("value") or "")) > EMBED_FIELD_VALUE_MAX else (
            str(field.get("value") or "\u200b")[: EMBED_FIELD_VALUE_MAX - 1] + "\u2026"
            if len(str(field.get("value") or "")) > EMBED_FIELD_VALUE_MAX
            else (str(field.get("value") or "") or "\u200b")
        ),
        "inline": bool(field.get("inline", False)),
    }


def _make_message(embeds: list[dict], *, components: list[dict] | None = None, ephemeral: bool = False) -> dict:
    msg: dict = {
        "embeds": embeds,
        "allowed_mentions": {"parse": []},
    }
    if components:
        msg["components"] = components
    if ephemeral:
        msg["flags"] = FLAG_EPHEMERAL
    return msg


def pack_embeds_into_messages(
    base_embed: dict,
    fields: list[dict],
    *,
    components: list[dict] | None = None,
    ephemeral: bool = False,
) -> list[dict]:
    """Attach fields to base_embed, overflowing excess fields into continuation follow-up messages."""
    primary = dict(base_embed)
    if "title" in primary and primary["title"] is not None:
        primary["title"] = truncate_text(primary["title"], EMBED_TITLE_MAX)
    if "description" in primary and primary["description"] is not None:
        desc = str(primary["description"])
        if len(desc) > EMBED_DESC_MAX:
            primary["description"] = desc[: EMBED_DESC_MAX - 1] + "\u2026"
    if isinstance(primary.get("footer"), dict) and primary["footer"].get("text") is not None:
        primary["footer"] = dict(
            primary["footer"],
            text=truncate_text(primary["footer"]["text"], EMBED_FOOTER_MAX),
        )
    primary["fields"] = []

    base_title = str(primary.get("title") or "Jol-Nar Rules Bot")
    cont_title = truncate_text(f"{base_title} (continued)", EMBED_TITLE_MAX)
    color = primary.get("color", COLOR_DEFAULT)

    def new_cont_embed() -> dict:
        return {
            "title": cont_title,
            "color": color,
            "fields": [],
            "footer": {"text": "Continued"},
        }

    embeds: list[dict] = [primary]
    current = primary

    for raw_f in fields or []:
        f = _clamp_field(raw_f)
        f_len = len(f["name"]) + len(f["value"])
        cur_count = len(current["fields"])
        cur_total = embed_char_count(current)

        if cur_count >= EMBED_MAX_FIELDS or (cur_count > 0 and cur_total + f_len > EMBED_TOTAL_MAX):
            current = new_cont_embed()
            embeds.append(current)
        elif cur_count == 0 and cur_total + f_len > EMBED_TOTAL_MAX:
            # Primary embed itself had almost no room left; move fields to continuation embed.
            current = new_cont_embed()
            embeds.append(current)

        current["fields"].append(f)

    # Emit one embed per message when overflowing so follow-ups are clean and always <= 6000 chars.
    messages: list[dict] = []
    for idx, emb in enumerate(embeds):
        if not emb["fields"]:
            emb.pop("fields", None)
        messages.append(
            _make_message(
                [emb],
                components=components if idx == 0 else None,
                ephemeral=ephemeral,
            )
        )
    return messages


def pack_overflow_embeds(
    embeds: list[dict],
    *,
    components: list[dict] | None = None,
    ephemeral: bool = False,
) -> list[dict]:
    """Pack a list of pre-built embeds into Discord messages honoring 10 embeds and 6000 chars/message."""
    if not embeds:
        return []
    messages: list[dict] = []
    batch: list[dict] = []
    batch_chars = 0

    for emb in embeds:
        c = embed_char_count(emb)
        if batch and (len(batch) >= EMBED_MAX_PER_MESSAGE or batch_chars + c > EMBED_TOTAL_MAX):
            messages.append(
                _make_message(
                    batch,
                    components=components if not messages else None,
                    ephemeral=ephemeral,
                )
            )
            batch = [emb]
            batch_chars = c
        else:
            batch.append(emb)
            batch_chars += c

    if batch:
        messages.append(
            _make_message(
                batch,
                components=components if not messages else None,
                ephemeral=ephemeral,
            )
        )
    return messages


def _format_link_fields(
    items: list[dict] | None,
    *,
    field_name: str,
    cont_name: str,
    include_citations: bool = False,
) -> list[dict]:
    lines: list[str] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        url = escape_md_link_url(raw.get("url") or "")
        if not url:
            continue
        label = escape_md_link_label(raw.get("title") or raw.get("url") or "Link", max_len=120)
        line = f"- [{label}]({url})"
        if include_citations:
            cit = str(raw.get("citations") or "").strip()
            if cit:
                line += f" [{truncate_text(cit, 32)}]"
        lines.append(line)

    chunks = split_lines_to_field_values(lines, EMBED_FIELD_VALUE_MAX)
    return [
        {"name": field_name if idx == 0 else cont_name, "value": val, "inline": False}
        for idx, val in enumerate(chunks)
    ]


def format_answer_messages(
    result: dict,
    *,
    share_id: str = "",
    share_url: str = "",
    log_id: str = "",
    vote_counts: dict | None = None,
    ephemeral: bool = False,
) -> list[dict]:
    """Format a bot.ask() result dict into Discord webhook message payloads."""
    scope = "homebrew" if result.get("scope") == "homebrew" else "official"
    confidence = str(result.get("confidence") or "").strip().lower()
    color = COLOR_CONFIDENCE.get(confidence, COLOR_DEFAULT)

    question = str(result.get("question") or "").strip()
    title = truncate_text(question or "Jol-Nar Rules Bot", EMBED_TITLE_MAX)

    raw_summary = str(result.get("discord_summary") or "").strip()
    if (
        not raw_summary
        or len(raw_summary) > bot.DISCORD_SUMMARY_MAX_CHARS
        or ("\n" not in raw_summary and len(raw_summary) > 140)
        or (confidence in ("high", "medium", "low") and "confidence" not in raw_summary.lower())
    ):
        description = bot.compress_for_discord(
            str(result.get("answer_markdown") or ""),
            confidence=confidence,
            confidence_text=str(result.get("confidence_text") or ""),
            raw_summary=raw_summary,
        )
    else:
        description = raw_summary

    fields: list[dict] = []
    if scope == "official" and result.get("homebrew_hint"):
        hb_url = "https://homebrew.tirules2.com/askjolnar"
        if question:
            hb_url += "?q=" + urllib.parse.quote(question[:300])
        fields.append({
            "name": "Are you asking a homebrew question?",
            "value": (
                "This answer only checks official rules. Re-run `/tirules` with "
                f"`homebrew: true` or ask on [homebrew.tirules2.com]({hb_url})."
            ),
            "inline": False,
        })
    fields.extend(
        _format_link_fields(
            result.get("tirules_links"),
            field_name="Relevant tirules2.com Notes (reference only)",
            cont_name="Relevant tirules2.com Notes (cont.)",
            include_citations=True,
        )
    )
    fields.extend(
        _format_link_fields(
            result.get("web_sources"),
            field_name="Web Sources Checked",
            cont_name="Web Sources Checked (cont.)",
            include_citations=False,
        )
    )

    disclaimer = (
        "AI ruling (Unofficial Discordant Stars homebrew) \u2014 verify at the table"
        if scope == "homebrew"
        else "AI ruling (official sources) \u2014 verify at the table"
    )
    if confidence == "other":
        disclaimer = "AI answer \u2014 not a ruling"
    footer_parts = [disclaimer]
    if result.get("cached"):
        footer_parts.append("Cached")
    elapsed_raw = result.get("elapsed_s")
    if elapsed_raw is not None and elapsed_raw != "":
        try:
            footer_parts.append(f"{float(elapsed_raw):.1f}s")
        except (TypeError, ValueError):
            pass
    if result.get("used_web_search"):
        footer_parts.append("Web search")
    footer_text = truncate_text(" \u00b7 ".join(footer_parts), EMBED_FOOTER_MAX)

    eff_log_id = str(log_id or result.get("log_id") or "").strip()
    eff_share_url = str(share_url or "").strip() or build_share_url(
        share_id or str(result.get("share_id") or ""),
        scope=scope,
    )
    base_embed = {
        "title": title,
        "description": description,
        "color": color,
        "footer": {"text": footer_text},
    }
    if eff_share_url:
        base_embed["url"] = eff_share_url

    components = build_answer_components(
        eff_log_id,
        eff_share_url,
        vote_counts=vote_counts,
    )
    return pack_embeds_into_messages(
        base_embed,
        fields,
        components=components,
        ephemeral=ephemeral,
    )


def format_error_message(
    message: str,
    *,
    title: str = "Jol-Nar Rules Bot",
    ephemeral: bool = True,
) -> dict:
    """Format an error response as a red Discord embed."""
    embed = {
        "title": truncate_text(title, EMBED_TITLE_MAX),
        "description": truncate_text(message or "Something went wrong.", EMBED_DESC_MAX),
        "color": COLOR_ERROR,
    }
    return _make_message([embed], ephemeral=ephemeral)


def format_status_message(
    message: str,
    *,
    title: str = "Jol-Nar Rules Bot",
) -> dict:
    """Format a brief intermediate status update embed for webhook PATCHes."""
    embed = {
        "title": truncate_text(title, EMBED_TITLE_MAX),
        "description": truncate_text(message or "Working\u2026", EMBED_DESC_MAX),
        "color": COLOR_INFO,
    }
    return _make_message([embed])


def format_card_autocomplete_choices(cards: list[dict]) -> list[dict]:
    """Format card index entries into Discord autocomplete choice dicts (max 25, <= 100 chars each)."""
    choices: list[dict] = []
    for c in (cards or [])[:AUTOCOMPLETE_MAX_CHOICES]:
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        category = str(c.get("category") or "")
        cat_label = retrieval.CARD_CATEGORY_LABELS.get(category, category.replace("_", " ").title())
        detail_source = str(c.get("faction") or "").strip() or str(c.get("era") or "").strip()
        meta_parts = [p for p in (cat_label, detail_source) if p]
        tags: list[str] = []
        if c.get("scope") == "homebrew":
            tags.append("[Homebrew]")
        if c.get("superseded"):
            tags.append("[Superseded]")
        suffix = ""
        if meta_parts:
            suffix = " (" + " \u00b7 ".join(meta_parts) + ")"
        if tags:
            suffix += " " + " ".join(tags)
        label = truncate_text(name + suffix, AUTOCOMPLETE_NAME_MAX)
        val = str(c.get("id") if c.get("id") is not None else name)[:AUTOCOMPLETE_VALUE_MAX]
        choices.append({"name": label, "value": val})
    return choices


def format_autocomplete_response(choices: list[dict]) -> dict:
    """Wrap autocomplete choices in a Discord type 8 interaction response."""
    return {
        "type": 8,
        "data": {
            "choices": list(choices or [])[:AUTOCOMPLETE_MAX_CHOICES],
        },
    }


def build_card_search_url(card_name: str, scope: str = "official") -> str:
    """Build a search link for the card on tirules2.com or homebrew.tirules2.com."""
    host = "homebrew.tirules2.com" if scope == "homebrew" else "tirules2.com"
    q = urllib.parse.quote_plus(str(card_name or "").strip())
    return f"https://{host}/search?q={q}"


def _strip_faction_slug(text: str) -> str:
    """Strip trailing internal AsyncTI4 slug like ' (nekro)' while keeping real subtitles."""
    s = str(text or "").strip()
    return _FACTION_SLUG_RE.sub("", s).strip()


def _format_tech_color(raw: str) -> tuple[str, int | None]:
    key = re.sub(r"\s+", "", str(raw or "").upper())
    for k, (label, _dot, color) in _TECH_COLOR_META.items():
        if re.sub(r"\s+", "", k) == key:
            return label, color
    cleaned = str(raw or "").strip().title()
    return cleaned, None


def _format_prereqs(prereq_str: str) -> str:
    s = str(prereq_str or "").strip().upper()
    if not s:
        return ""
    dots = []
    for ch in s:
        if ch in _PREREQ_DOT:
            dots.append(_PREREQ_DOT[ch])
        elif ch.strip():
            dots.append(ch)
    return "".join(dots)


def _format_synergy(raw: str) -> str:
    parts = [p.strip() for p in re.split(r"[/,|]+", str(raw or "")) if p.strip()]
    rendered = []
    for p in parts:
        lbl, _ = _format_tech_color(p)
        rendered.append(lbl)
    return " / ".join(rendered) if rendered else str(raw or "").strip()


def _expand_starting_fleet(raw: str) -> str:
    """Expand AsyncTI4 fleet shorthand ('dn,2 cv,ff,2 inf j,sd n') into readable counts."""
    s = str(raw or "").strip()
    if not s:
        return ""
    counts: dict[str, int] = {}
    order: list[str] = []
    for token in s.split(","):
        tok = token.strip().lower()
        if not tok:
            continue
        m = re.match(r"^(\d+)?\s*([a-z]+)(?:\s+[a-z0-9]+)?$", tok)
        if not m:
            return s
        qty = int(m.group(1) or "1")
        code = m.group(2)
        if code not in _FLEET_UNIT_NAMES:
            return s
        if code not in counts:
            counts[code] = 0
            order.append(code)
        counts[code] += qty
    if not order:
        return s
    parts = []
    for code in order:
        qty = counts[code]
        sing, plur = _FLEET_UNIT_NAMES[code]
        parts.append(f"{qty} {sing if qty == 1 else plur}")
    return ", ".join(parts)


def _format_body_keywords(text: str) -> str:
    """Bold common leading structural keywords without modifying any rules wording."""
    lines = []
    for ln in str(text or "").splitlines():
        s = ln.strip()
        if not s:
            lines.append("")
            continue
        s = re.sub(r"^(ACTION|DEPLOY|FOR|AGAINST|PRIMARY|SECONDARY):\s*", lambda m: f"**{m.group(1).title() if m.group(1) in ('FOR','AGAINST','PRIMARY','SECONDARY') else m.group(1)}:** ", s)
        s = re.sub(r"^(For|Against):\s*", r"**\1:** ", s)
        lines.append(s)
    return "\n".join(lines).strip()


def _split_strategy_bullets(raw: str) -> list[str]:
    """Split inline '- Item one. - Item two.' strategy card lists into clean bullet lines."""
    s = str(raw or "").strip()
    if not s:
        return []
    parts = re.split(r"(?:^|\s)-\s+", s)
    bullets = [p.strip() for p in parts if p.strip()]
    if len(bullets) <= 1 and s.startswith("-"):
        return [s.lstrip("- ").strip()]
    return bullets


def _format_unit_stats_line(line: str) -> tuple[str, str]:
    """Parse 'Cost 8 | Combat 9x2 | Move 1 | SUSTAIN DAMAGE | Ship' into (stat_bar, keywords)."""
    stats: list[str] = []
    keywords: list[str] = []
    for raw_part in line.split("|"):
        p = raw_part.strip()
        if not p:
            continue
        low = p.lower()
        if low in _UNIT_STAT_SKIP or low.startswith(("requires tech:", "upgrades from:", "type:")):
            continue
        m_stat = re.match(r"^(Cost|Combat|Move|Capacity)\s+(.+)$", p, flags=re.I)
        if m_stat:
            label = m_stat.group(1).title()
            val = m_stat.group(2).strip().replace("x", "\u00d7")
            stats.append(f"**{label}** `{val}`")
        else:
            keywords.append(f"`{p}`")
    stat_bar = " \u00b7 ".join(stats)
    kw_bar = f"**Keywords:** {' \u00b7 '.join(keywords)}" if keywords else ""
    return stat_bar, kw_bar


def _parse_card_for_discord(card: dict) -> dict:
    """Convert a corpus card record into human-friendly Discord embed components."""
    scope = "homebrew" if card.get("scope") == "homebrew" else "official"
    superseded = bool(card.get("superseded"))
    name = str(card.get("name") or "Unknown Card").strip()
    category = str(card.get("category") or "").strip()
    era = str(card.get("era") or "").strip()
    faction = _strip_faction_slug(card.get("faction") or "")
    cat_label = retrieval.CARD_CATEGORY_LABELS.get(category, category.replace("_", " ").title())

    raw_text = str(card.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    lines = [ln.strip() for ln in raw_text.splitlines()]
    first = lines[0] if lines else ""
    body_lines = lines[1:] if len(lines) > 1 else []

    header_era = ""
    header_type = ""
    header_rest = ""
    has_rag_header = False
    m_hdr = _RAG_HEADER_RE.match(first)
    if m_hdr:
        has_rag_header = True
        header_era = m_hdr.group(1).strip()
        header_type = m_hdr.group(2).strip()
        header_rest = m_hdr.group(3).strip()

    eff_era = era or header_era
    if scope == "homebrew" and eff_era.lower() == "discordant stars (homebrew)":
        eff_era = "Discordant Stars"

    # Default eyebrow, title, color, description, fields
    author_parts: list[str] = []
    if scope == "homebrew":
        author_parts.append("Homebrew")
    eyebrow_cat = cat_label
    if category == "leaders" and header_type in ("Agent", "Commander", "Hero"):
        eyebrow_cat = header_type
    author_parts.append(eyebrow_cat)

    color = _CATEGORY_COLORS.get(category, COLOR_CARD_OFFICIAL)
    title = name
    fields: list[dict] = []
    meta_top_lines: list[str] = []
    remaining_lines: list[str] = []

    if not has_rag_header:
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = raw_text or "(no text available)"
    elif category == "technologies":
        m_meta = re.search(r"\(([^)]+)\)\s*$", header_rest)
        tech_color_label = ""
        prereqs = ""
        if m_meta:
            meta_inner = m_meta.group(1)
            for part in re.split(r"[;|]", meta_inner):
                p = part.strip()
                if not p:
                    continue
                if p.lower().startswith("prerequisites:"):
                    prereqs = _format_prereqs(p.split(":", 1)[1].strip())
                elif p.lower().startswith("faction:"):
                    if not faction:
                        faction = _strip_faction_slug(p.split(":", 1)[1].strip())
                else:
                    lbl, t_color = _format_tech_color(p)
                    tech_color_label = lbl
                    if t_color is not None:
                        color = t_color
        stat_bits = []
        if tech_color_label:
            stat_bits.append(f"**{tech_color_label}**")
        if prereqs:
            stat_bits.append(f"Prerequisites: {prereqs}")
        if stat_bits:
            meta_top_lines.append(" \u00b7 ".join(stat_bits))
        remaining_lines = body_lines
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category == "units":
        m_type = re.search(r"\(type:\s*([^)]+)\)", header_rest, flags=re.I)
        if m_type:
            unit_type = m_type.group(1).strip().replace("_", " ").title()
            author_parts = ([p for p in author_parts[:1] if p == "Homebrew"]) + [f"Unit \u00b7 {unit_type}"]
        idx = 0
        while idx < len(body_lines):
            ln = body_lines[idx]
            if not ln:
                idx += 1
                continue
            if ln.lower().startswith("faction:"):
                if not faction:
                    faction = _strip_faction_slug(ln.split(":", 1)[1].strip())
                idx += 1
                continue
            if re.match(r"^(Cost|Combat|Move|Capacity)\s+", ln, flags=re.I) and "|" in ln:
                stat_bar, kw_bar = _format_unit_stats_line(ln)
                if stat_bar:
                    meta_top_lines.append(stat_bar)
                if kw_bar:
                    meta_top_lines.append(kw_bar)
                idx += 1
                continue
            remaining_lines.extend(body_lines[idx:])
            break
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category == "action_cards":
        idx = 0
        for ln in body_lines:
            if not ln:
                idx += 1
                continue
            if re.match(r"^Phase:\s*", ln, flags=re.I):
                bits = []
                for p in ln.split("|"):
                    ps = p.strip()
                    if ps.lower().startswith("phase:"):
                        bits.append(f"**Phase:** {ps.split(':', 1)[1].strip()}")
                    elif ps.lower().startswith("window:"):
                        bits.append(f"**Timing:** {ps.split(':', 1)[1].strip()}")
                    elif ps:
                        bits.append(ps)
                if bits:
                    meta_top_lines.append(" \u00b7 ".join(bits))
                idx += 1
            else:
                break
        remaining_lines = body_lines[idx:]
        if eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category == "agendas":
        m_sub = re.search(r"\(([^)]+)\)", header_type)
        if m_sub:
            author_parts = ([p for p in author_parts[:1] if p == "Homebrew"]) + [f"Agenda \u00b7 {m_sub.group(1).strip()}"]
        if eff_era:
            author_parts.append(eff_era)
        for ln in body_lines:
            if not ln:
                continue
            if ln.lower().startswith("elect:"):
                elect_val = ln.split(":", 1)[1].strip()
                elect_val = re.sub(r"^Elect\s+", "", elect_val, flags=re.I)
                meta_top_lines.append(f"**Elect:** {elect_val}")
            elif re.match(r"^(For|Against):", ln, flags=re.I):
                k, v = ln.split(":", 1)
                if remaining_lines:
                    remaining_lines.append("")
                remaining_lines.append(f"**{k.strip().title()}:** {v.strip()}")
            else:
                if remaining_lines:
                    remaining_lines.append("")
                remaining_lines.append(ln)
        description = ""
    elif category == "leaders":
        # Extract parenthetical epithet / ability subtitle from header_rest
        subtitle = ""
        m_after = re.search(r"\(([^)]+)\)(?:\s*[\u2014\-]+\s*(.+))?$", header_rest)
        if m_after:
            epithet = m_after.group(1).strip()
            ability_name = (m_after.group(2) or "").strip()
            subtitle = f"{epithet} \u2014 {ability_name}" if ability_name else epithet
        if subtitle:
            meta_top_lines.append(f"*{subtitle}*")
        for ln in body_lines:
            if not ln:
                continue
            if ln.lower().startswith("faction:"):
                if not faction:
                    faction = _strip_faction_slug(ln.split(":", 1)[1].strip())
            elif ln.lower().startswith("unlock:"):
                meta_top_lines.append(f"**Unlock:** {ln.split(':', 1)[1].strip()}")
            else:
                remaining_lines.append(ln)
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category == "strategy_cards":
        m_init = re.search(r"\((\d+)\)", header_type)
        if m_init:
            author_parts = ([p for p in author_parts[:1] if p == "Homebrew"]) + [f"Strategy Card \u00b7 Initiative {m_init.group(1)}"]
        if eff_era:
            author_parts.append(eff_era)
        sections: list[str] = []
        for ln in body_lines:
            if not ln:
                continue
            m_sec = re.match(r"^(Primary|Secondary):\s*(.+)$", ln, flags=re.I)
            if m_sec:
                label = m_sec.group(1).title()
                bullets = _split_strategy_bullets(m_sec.group(2))
                sec_block = f"**{label}**\n" + "\n".join(f"\u2022 {b}" for b in bullets)
                sections.append(sec_block)
            else:
                sections.append(ln)
        description = "\n\n".join(sections)
    elif category in ("planets", "ocean_cards"):
        for ln in body_lines:
            if not ln:
                continue
            if re.match(r"^Resources\s+\d+", ln, flags=re.I):
                bits = []
                for p in ln.split("|"):
                    ps = p.strip()
                    low = ps.lower()
                    if re.match(r"^resources\s+", low):
                        bits.append(f"**Resources** {ps.split(None, 1)[1]}")
                    elif re.match(r"^influence\s+", low):
                        bits.append(f"**Influence** {ps.split(None, 1)[1]}")
                    elif low.startswith("trait:"):
                        bits.append(f"**Trait** {ps.split(':', 1)[1].strip().title()}")
                    elif low.startswith("tech specialty:"):
                        lbl, _ = _format_tech_color(ps.split(":", 1)[1].strip())
                        bits.append(f"**Tech Specialty** {lbl}")
                    elif low.startswith("homeworld:"):
                        hw = _strip_faction_slug(ps.split(":", 1)[1].strip())
                        bits.append(f"**Homeworld** {hw}")
                    elif low == "legendary":
                        bits.append("\u2b50 **Legendary**")
                    elif ps:
                        bits.append(ps)
                if bits:
                    meta_top_lines.append(" \u00b7 ".join(bits))
            elif ln.lower().startswith("legendary ability"):
                if ":" in ln:
                    lbl, body = ln.split(":", 1)
                    remaining_lines.append(f"**{lbl.strip()}:** {body.strip()}")
                else:
                    remaining_lines.append(ln)
            else:
                remaining_lines.append(ln)
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category in ("public_objectives", "secret_objectives"):
        m_sub = re.search(r"\(([^)]+)\)", header_type)
        phase = ""
        vp = ""
        if m_sub:
            for part in m_sub.group(1).split(","):
                ps = part.strip()
                if re.match(r"^\d+\s*VP$", ps, flags=re.I):
                    vp = ps.upper()
                elif "phase" in ps.lower():
                    phase = ps
        parts = [p for p in author_parts[:1] if p == "Homebrew"] + [cat_label]
        if vp:
            parts.append(vp)
        if phase:
            parts.append(phase)
        author_parts = parts
        remaining_lines = body_lines
        description = ""
    elif category == "explores":
        m_sub = re.search(r"\(([^)]+)\)", header_type)
        if m_sub:
            meta_top_lines.append(f"*{m_sub.group(1).strip()}*")
        if eff_era:
            author_parts.append(eff_era)
        remaining_lines = body_lines
        description = ""
    elif category == "breakthroughs":
        for ln in body_lines:
            if not ln:
                continue
            if ln.lower().startswith("faction:") or "synergy:" in ln.lower():
                bits = []
                for p in ln.split("|"):
                    ps = p.strip()
                    if ps.lower().startswith("faction:"):
                        if not faction:
                            faction = _strip_faction_slug(ps.split(":", 1)[1].strip())
                    elif ps.lower().startswith("synergy:"):
                        bits.append(f"**Synergy:** {_format_synergy(ps.split(':', 1)[1].strip())}")
                    elif ps:
                        bits.append(ps)
                if bits:
                    meta_top_lines.append(" \u00b7 ".join(bits))
            else:
                remaining_lines.append(ln)
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category == "promissory_notes":
        for ln in body_lines:
            if not ln:
                continue
            if ln.lower().startswith("faction:"):
                extra = []
                for p in ln.split("|"):
                    ps = p.strip()
                    if ps.lower().startswith("faction:"):
                        if not faction:
                            faction = _strip_faction_slug(ps.split(":", 1)[1].strip())
                    elif ps:
                        extra.append(f"*{ps}*")
                if extra:
                    meta_top_lines.append(" \u00b7 ".join(extra))
            else:
                remaining_lines.append(ln)
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""
    elif category == "factions":
        for ln in body_lines:
            if not ln or ":" not in ln:
                continue
            k, v = ln.split(":", 1)
            key = k.strip()
            val = v.strip()
            if not val:
                continue
            if key.lower() == "starting fleet":
                val = _expand_starting_fleet(val)
            inline = key.lower() in ("commodities", "home planets")
            fields.append({
                "name": truncate_text(key, EMBED_FIELD_NAME_MAX),
                "value": truncate_text(val, EMBED_FIELD_VALUE_MAX),
                "inline": inline,
            })
        if eff_era:
            author_parts.append(eff_era)
        description = ""
    else:
        # Abilities, relics, attachments, galactic events, generic cards, rule cards
        for ln in body_lines:
            if not ln:
                if remaining_lines and remaining_lines[-1] != "":
                    remaining_lines.append("")
                continue
            if ln.lower().startswith("faction:"):
                if not faction:
                    faction = _strip_faction_slug(ln.split(":", 1)[1].strip())
            elif ln.lower().startswith("complexity:"):
                meta_top_lines.append(f"**Complexity:** {ln.split(':', 1)[1].strip()}")
            elif ln.lower().startswith("tech specialty:"):
                specs = [_format_tech_color(p)[0] for p in ln.split(":", 1)[1].split(",") if p.strip()]
                meta_top_lines.append(f"**Tech Specialty:** {', '.join(specs)}")
            else:
                remaining_lines.append(ln)
        if faction:
            author_parts.append(faction)
        elif eff_era:
            author_parts.append(eff_era)
        description = ""

    if not description and not fields:
        blocks = []
        if meta_top_lines:
            blocks.append("\n".join(meta_top_lines))
        body_text = _format_body_keywords("\n".join(remaining_lines).strip())
        if body_text:
            blocks.append(body_text)
        description = "\n\n".join(blocks).strip()
        if not description:
            description = raw_text or "(no text available)"
    elif meta_top_lines and not description and fields:
        description = "\n".join(meta_top_lines)

    # Homebrew and superseded colors override category/tech accent colors so status is unmistakable.
    if superseded:
        color = COLOR_CARD_SUPERSEDED
        title = f"{name} [Superseded]"
    elif scope == "homebrew":
        color = COLOR_CARD_HOMEBREW

    footer_text = (
        "Unofficial Homebrew (Discordant Stars)"
        if scope == "homebrew"
        else f"Official TI4 \u00b7 {eff_era}" if eff_era else "Official TI4"
    )
    if superseded:
        footer_text += " \u00b7 Superseded version"

    return {
        "author": truncate_text(" \u00b7 ".join(p for p in author_parts if p), EMBED_AUTHOR_MAX),
        "title": truncate_text(title, EMBED_TITLE_MAX),
        "color": color,
        "description": description,
        "fields": fields,
        "footer": truncate_text(footer_text, EMBED_FOOTER_MAX),
    }


def format_card_messages(card: dict, *, ephemeral: bool = False) -> list[dict]:
    """Format a verbatim card/component lookup into human-friendly Discord message payloads."""
    scope = "homebrew" if card.get("scope") == "homebrew" else "official"
    name = str(card.get("name") or "Unknown Card").strip()
    category = str(card.get("category") or "")
    parsed = _parse_card_for_discord(card)

    search_url = build_card_search_url(name, scope=scope)
    embed_url = CARD_CATEGORY_PAGES.get(category, search_url) if scope == "official" else search_url

    desc_chunks = split_text_chunks(parsed["description"], max_len=EMBED_DESC_MAX) if parsed["description"] else [""]
    embeds: list[dict] = []
    for idx, chunk in enumerate(desc_chunks):
        if idx == 0:
            emb: dict = {
                "title": parsed["title"],
                "url": embed_url,
                "color": parsed["color"],
                "footer": {"text": parsed["footer"]},
            }
            if parsed["author"]:
                emb["author"] = {"name": parsed["author"]}
            if chunk:
                emb["description"] = chunk
            if parsed["fields"]:
                emb["fields"] = parsed["fields"]
        else:
            emb = {
                "title": truncate_text(f"{name} (continued)", EMBED_TITLE_MAX),
                "description": chunk,
                "color": parsed["color"],
                "footer": {"text": truncate_text(f"Continued ({idx + 1}/{len(desc_chunks)})", EMBED_FOOTER_MAX)},
            }
        embeds.append(emb)

    btn_label = "Search on homebrew.tirules2.com" if scope == "homebrew" else "Search on tirules2.com"
    components = [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 5,
                    "label": btn_label,
                    "url": search_url,
                }
            ],
        }
    ]
    return pack_overflow_embeds(embeds, components=components, ephemeral=ephemeral)


def main():
    ap = argparse.ArgumentParser(description="Format a bot.py --json payload, /card lookup, or autocomplete response as Discord JSON.")
    ap.add_argument("--share-id", default="", help="Optional share_id for the Full Answer & Follow Up link button")
    ap.add_argument("--log-id", default="", help="Optional log_id for feedback buttons")
    ap.add_argument("--ephemeral", action="store_true", help="Include ephemeral flag (64) on message payloads")
    ap.add_argument("--card", default="", help="Look up and format a card embed from corpus.sqlite")
    ap.add_argument("--autocomplete", default=None, help="Return Discord autocomplete JSON (type 8) for a query")
    ap.add_argument("--homebrew", action="store_true", help="Include Discordant Stars homebrew cards (off by default)")
    ap.add_argument("--db", default=retrieval.DEFAULT_DB, help="Path to corpus.sqlite")
    args = ap.parse_args()

    scope = "homebrew" if args.homebrew else "official"
    if args.autocomplete is not None:
        conn = retrieval.open_db(args.db)
        try:
            hits = retrieval.autocomplete_cards(conn, args.autocomplete, scope=scope, limit=25)
        finally:
            conn.close()
        resp = format_autocomplete_response(format_card_autocomplete_choices(hits))
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return

    if args.card:
        conn = retrieval.open_db(args.db)
        try:
            card = retrieval.resolve_card(conn, args.card, scope=scope)
        finally:
            conn.close()
        if card is None:
            print(json.dumps(format_error_message(f"No card found matching '{args.card}'."), ensure_ascii=False, indent=2))
            sys.exit(1)
        messages = format_card_messages(card, ephemeral=args.ephemeral)
        print(json.dumps(messages, ensure_ascii=False, indent=2))
        return

    data = json.load(sys.stdin)
    messages = format_answer_messages(
        data,
        share_id=args.share_id,
        log_id=args.log_id,
        ephemeral=args.ephemeral,
    )
    print(json.dumps(messages, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

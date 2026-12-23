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
        or len(raw_summary) >= 500
        or (confidence in ("high", "medium", "low") and "confidence" not in raw_summary.lower())
    ):
        description = bot.compress_for_discord(
            str(result.get("answer_markdown") or ""),
            confidence=confidence,
            raw_summary=raw_summary,
        )
    else:
        description = raw_summary

    fields: list[dict] = []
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


def format_card_messages(card: dict, *, ephemeral: bool = False) -> list[dict]:
    """Format a verbatim card/component lookup into Discord webhook/interaction message payloads."""
    scope = "homebrew" if card.get("scope") == "homebrew" else "official"
    superseded = bool(card.get("superseded"))
    if superseded:
        color = COLOR_CARD_SUPERSEDED
    elif scope == "homebrew":
        color = COLOR_CARD_HOMEBREW
    else:
        color = COLOR_CARD_OFFICIAL

    name = str(card.get("name") or "Unknown Card").strip()
    title = truncate_text(name + (" [Superseded]" if superseded else ""), EMBED_TITLE_MAX)
    category = str(card.get("category") or "")
    cat_label = retrieval.CARD_CATEGORY_LABELS.get(category, category.replace("_", " ").title())
    era = str(card.get("era") or "").strip()
    faction = str(card.get("faction") or "").strip()

    search_url = build_card_search_url(name, scope=scope)
    embed_url = CARD_CATEGORY_PAGES.get(category, search_url) if scope == "official" else search_url

    meta_fields: list[dict] = []
    if cat_label:
        meta_fields.append({"name": "Category", "value": truncate_text(cat_label, EMBED_FIELD_VALUE_MAX), "inline": True})
    if era:
        meta_fields.append({"name": "Era", "value": truncate_text(era, EMBED_FIELD_VALUE_MAX), "inline": True})
    if faction:
        meta_fields.append({"name": "Faction", "value": truncate_text(faction, EMBED_FIELD_VALUE_MAX), "inline": True})

    footer_base = (
        "Unofficial Homebrew (Discordant Stars) \u00b7 Verbatim card text"
        if scope == "homebrew"
        else "Official TI4 Component Text \u00b7 tirules2.com"
    )
    if superseded:
        footer_base += " \u00b7 Superseded version"
    footer_text = truncate_text(footer_base, EMBED_FOOTER_MAX)

    raw_text = str(card.get("text") or "(no text available)").strip()
    desc_chunks = split_text_chunks(raw_text, max_len=EMBED_DESC_MAX) or ["(no text available)"]

    embeds: list[dict] = []
    for idx, chunk in enumerate(desc_chunks):
        if idx == 0:
            emb: dict = {
                "title": title,
                "url": embed_url,
                "description": chunk,
                "color": color,
                "footer": {"text": footer_text},
            }
            if meta_fields:
                emb["fields"] = meta_fields
        else:
            emb = {
                "title": truncate_text(f"{name} (continued)", EMBED_TITLE_MAX),
                "description": chunk,
                "color": color,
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

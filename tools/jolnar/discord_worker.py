#!/usr/bin/env python3
"""Async AWS Lambda worker for Discord /tirules queries and /card overflow follow-ups.

Invoked asynchronously (InvocationType="Event") by discord_ack.py. Runs bot.ask(),
saves permanent share#<id> and log#... records in DynamoDB, updates the shared cache
and monthly budget counter, and PATCHes Discord's interaction webhook with embeds
and interactive buttons (plus follow-up POSTs if overflow occurs).
"""
import json
import os
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
import discord_format
import retrieval
import state

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://tirules2.com, 1.0)"


def _discord_webhook_request(method: str, url: str, payload: dict, timeout: int = 15) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": DISCORD_USER_AGENT,
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        sys.stderr.write(f"[jolnar-discord] Webhook {method} HTTP {e.code}: {detail}\n")
        raise


def patch_original_response(app_id: str, token: str, payload: dict) -> dict:
    """PATCH @original interaction response (strips flags; ephemerality is set on the ACK)."""
    clean = dict(payload)
    clean.pop("flags", None)
    url = f"{DISCORD_API_BASE}/webhooks/{app_id}/{token}/messages/@original"
    return _discord_webhook_request("PATCH", url, clean)


def post_followup_message(app_id: str, token: str, payload: dict) -> dict:
    """POST a follow-up webhook message (preserves flags: 64 for ephemeral replies)."""
    url = f"{DISCORD_API_BASE}/webhooks/{app_id}/{token}"
    return _discord_webhook_request("POST", url, payload)


def send_discord_messages(app_id: str, token: str, messages: list[dict]) -> None:
    if not messages:
        return
    patch_original_response(app_id, token, messages[0])
    for followup in messages[1:]:
        post_followup_message(app_id, token, followup)


def _handle_card_overflow(event: dict, app_id: str, token: str) -> None:
    query = str(event.get("query") or "").strip()
    scope = "homebrew" if event.get("scope") == "homebrew" else "official"
    private = bool(event.get("private", False))
    if not state.ensure_corpus():
        patch_original_response(app_id, token, discord_format.format_error_message("Card database is temporarily unavailable."))
        return
    conn = retrieval.open_db(state.CORPUS_LOCAL)
    try:
        card = retrieval.resolve_card(conn, query, scope=scope)
    finally:
        conn.close()
    if card is None:
        patch_original_response(app_id, token, discord_format.format_error_message(f"No card found matching `{query}`."))
        return
    messages = discord_format.format_card_messages(card, ephemeral=private)
    send_discord_messages(app_id, token, messages)


def _handle_tirules(event: dict, app_id: str, token: str) -> None:
    question = str(event.get("question") or "").strip()[:1200]
    scope = "homebrew" if event.get("scope") == "homebrew" else "official"
    private = bool(event.get("private", False))
    thinking = str(event.get("thinking_level") or "medium")
    if thinking not in ("minimal", "low", "medium", "high"):
        thinking = "medium"

    if not question:
        patch_original_response(app_id, token, discord_format.format_error_message("Question is required."))
        return
    if not state.ensure_corpus():
        patch_original_response(app_id, token, discord_format.format_error_message("Rules corpus database is temporarily unavailable."))
        return

    # Shared 7-day cache check
    cached = state.get_cached_answer(question, scope, thinking)
    if cached is not None:
        log_id = state.log_query(
            question,
            0.0,
            scope=scope,
            cached=True,
            used_web_search=bool(cached.get("used_web_search")),
            result=cached,
            source="discord",
        )
        cached["log_id"] = log_id
        share_id = state.save_shared_answer(cached, source="discord")
        messages = discord_format.format_answer_messages(
            cached,
            share_id=share_id,
            log_id=log_id,
            ephemeral=private,
        )
        send_discord_messages(app_id, token, messages)
        return

    # Shared monthly budget cap check
    spent = state.get_monthly_spend_usd()
    if spent >= state.MONTHLY_BUDGET_USD:
        patch_original_response(
            app_id,
            token,
            discord_format.format_error_message(
                f"Monthly budget cap reached (${spent:.2f} / ${state.MONTHLY_BUDGET_USD:.2f}). Please wait until next month."
            ),
        )
        return

    api_key = state.get_gemini_key()
    if not api_key:
        patch_original_response(
            app_id,
            token,
            discord_format.format_error_message("Jol-Nar AI backend is not configured right now."),
        )
        return

    sent_web_status = False

    def on_progress(ev: dict) -> None:
        nonlocal sent_web_status
        if not sent_web_status and ev.get("stage") == "web_search":
            sent_web_status = True
            try:
                patch_original_response(
                    app_id,
                    token,
                    discord_format.format_status_message("Primary sources inconclusive \u2014 checking web rulings\u2026"),
                )
            except Exception as e:
                sys.stderr.write(f"[jolnar-discord] Progress PATCH error: {e}\n")

    res = bot.ask(
        question,
        scope=scope,
        db_path=state.CORPUS_LOCAL,
        model=state.GEMINI_MODEL,
        api_key=api_key,
        brave_api_key=state.get_brave_api_key(),
        bgg_token=state.get_bgg_token(),
        bgg_cache_get=state.get_cached_bgg_thread,
        bgg_cache_put=state.put_cached_bgg_thread,
        thinking_level=thinking,
        on_progress=on_progress,
    )
    res["cached"] = False

    cost_usd = float((res.get("cost") or {}).get("total_cost_post_free_usd") or 0.0)
    state.record_monthly_spend(cost_usd)
    log_id = state.log_query(
        question,
        cost_usd,
        scope=scope,
        cached=False,
        used_web_search=bool(res.get("used_web_search")),
        result=res,
        source="discord",
    )
    # Cache before attaching per-request log_id so cached copies don't share one log row.
    state.put_cached_answer(question, scope, thinking, res)
    res["log_id"] = log_id
    share_id = state.save_shared_answer(res, source="discord")

    messages = discord_format.format_answer_messages(
        res,
        share_id=share_id,
        log_id=log_id,
        ephemeral=private,
    )
    send_discord_messages(app_id, token, messages)


def lambda_handler(event: dict, context=None) -> dict:
    """Async Lambda entrypoint invoked by discord_ack.py."""
    app_id = str((event or {}).get("application_id") or "").strip()
    token = str((event or {}).get("token") or "").strip()
    action = str((event or {}).get("action") or "tirules").strip()
    if not app_id or not token:
        sys.stderr.write("[jolnar-discord] Worker event missing application_id or token\n")
        return {"ok": False, "error": "missing_webhook_credentials"}

    try:
        if action == "card_overflow":
            _handle_card_overflow(event, app_id, token)
        else:
            _handle_tirules(event, app_id, token)
        return {"ok": True, "action": action}
    except Exception as e:
        sys.stderr.write(f"[jolnar-discord] Worker error ({action}): {e}\n")
        try:
            patch_original_response(
                app_id,
                token,
                discord_format.format_error_message("Something went wrong while answering your question. Please try again."),
            )
        except Exception as pe:
            sys.stderr.write(f"[jolnar-discord] Failed to PATCH error embed: {pe}\n")
        return {"ok": False, "error": str(e)}

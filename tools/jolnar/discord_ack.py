#!/usr/bin/env python3
"""AWS Lambda Function URL handler for Discord HTTP Interactions (Ack / Router).

Handles all interactions well inside Discord's 3-second deadline:
  - GET / or /health           -> lightweight health check
  - PING (type 1)              -> {"type": 1}
  - AUTOCOMPLETE (type 4)      -> /card live suggestions (homebrew off by default)
  - MESSAGE_COMPONENT (type 3) -> deduplicated feedback buttons (live count update)
  - /card (type 2)             -> instant verbatim card embed (overflows to worker if needed)
  - /tirules (type 2)          -> checks Discord rate limits, invokes worker async, returns type 5
"""
import base64
import hashlib
import json
import os
import re
import sys

import boto3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import discord_format
import retrieval
import state

WORKER_FUNCTION_NAME = os.environ.get("WORKER_FUNCTION_NAME", "")
MAX_BODY_BYTES = 128 * 1024
_FB_CUSTOM_ID_RE = re.compile(r"^fb:(up|down):(log#\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z#[0-9a-f]{6,16})$")
_BUNDLED_CARD_INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cards_index.json")

_lambda = None
_cached_card_index: list[dict] | None = None


def _get_lambda():
    global _lambda
    if _lambda is None:
        _lambda = boto3.client("lambda")
    return _lambda


# ---------------------------------------------------------------------------
# Pure-Python RFC 8032 Ed25519 verifier (fallback when PyNaCl isn't installed)
# ---------------------------------------------------------------------------
_ED_P = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, -1, _ED_P)) % _ED_P
_ED_SQRT_M1 = pow(2, (_ED_P - 1) // 4, _ED_P)


def _ed_recover_x(y: int, sign: int) -> int | None:
    if y >= _ED_P:
        return None
    x2 = (y * y - 1) * pow(_ED_D * y * y + 1, -1, _ED_P) % _ED_P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_ED_P + 3) // 8, _ED_P)
    if (x * x - x2) % _ED_P != 0:
        x = (x * _ED_SQRT_M1) % _ED_P
    if (x * x - x2) % _ED_P != 0:
        return None
    if (x & 1) != sign:
        x = _ED_P - x
    return x


def _ed_point_add(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = (y1 - x1) * (y2 - x2) % _ED_P
    b = (y1 + x1) * (y2 + x2) % _ED_P
    c = (t1 * 2 * _ED_D * t2) % _ED_P
    d = (z1 * 2 * z2) % _ED_P
    e = (b - a) % _ED_P
    f = (d - c) % _ED_P
    g = (d + c) % _ED_P
    h = (b + a) % _ED_P
    return (e * f % _ED_P, g * h % _ED_P, f * g % _ED_P, e * h % _ED_P)


def _ed_point_mul(s: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    res = (0, 1, 1, 0)
    addend = pt
    while s > 0:
        if s & 1:
            res = _ed_point_add(res, addend)
        addend = _ed_point_add(addend, addend)
        s >>= 1
    return res


def _ed_point_equal(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> bool:
    if (p1[0] * p2[2] - p2[0] * p1[2]) % _ED_P != 0:
        return False
    if (p1[1] * p2[2] - p2[1] * p1[2]) % _ED_P != 0:
        return False
    return True


def _ed_point_decompress(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _ed_recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _ED_P)


_ED_BY = (4 * pow(5, -1, _ED_P)) % _ED_P
_ED_BX = _ed_recover_x(_ED_BY, 0)
_ED_BASE = (_ED_BX, _ED_BY, 1, (_ED_BX * _ED_BY) % _ED_P)


def _verify_ed25519_pure(pub_bytes: bytes, sig_bytes: bytes, msg: bytes) -> bool:
    if len(pub_bytes) != 32 or len(sig_bytes) != 64:
        return False
    r_pt = _ed_point_decompress(sig_bytes[:32])
    a_pt = _ed_point_decompress(pub_bytes)
    if r_pt is None or a_pt is None:
        return False
    s = int.from_bytes(sig_bytes[32:], "little")
    if s >= _ED_L:
        return False
    k = int.from_bytes(hashlib.sha512(sig_bytes[:32] + pub_bytes + msg).digest(), "little") % _ED_L
    lhs = _ed_point_mul(s, _ED_BASE)
    rhs = _ed_point_add(r_pt, _ed_point_mul(k, a_pt))
    return _ed_point_equal(lhs, rhs)


def verify_discord_signature(public_key_hex: str, signature_hex: str, timestamp: str, raw_body: bytes) -> bool:
    """Verify Discord's X-Signature-Ed25519 header over timestamp + raw_body."""
    pk_s = str(public_key_hex or "").strip()
    sig_s = str(signature_hex or "").strip()
    ts_s = str(timestamp or "")
    if not pk_s or not sig_s or not ts_s:
        return False
    try:
        pub_bytes = bytes.fromhex(pk_s)
        sig_bytes = bytes.fromhex(sig_s)
    except ValueError:
        return False
    if len(pub_bytes) != 32 or len(sig_bytes) != 64:
        return False
    message = ts_s.encode("utf-8") + (raw_body or b"")

    try:
        from nacl.signing import VerifyKey  # type: ignore

        VerifyKey(pub_bytes).verify(message, sig_bytes)
        return True
    except ImportError:
        pass
    except Exception:
        return False

    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey  # type: ignore

        Ed25519PublicKey.from_public_bytes(pub_bytes).verify(sig_bytes, message)
        return True
    except ImportError:
        pass
    except Exception:
        return False

    try:
        return _verify_ed25519_pure(pub_bytes, sig_bytes, message)
    except Exception:
        return False


def _json_response(status: int, payload: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json; charset=utf-8",
            "X-Robots-Tag": "noindex, nofollow",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(payload, ensure_ascii=False),
    }


def _ephemeral_reply(content_or_embed: str | dict) -> dict:
    if isinstance(content_or_embed, dict):
        data = dict(content_or_embed)
        data["flags"] = discord_format.FLAG_EPHEMERAL
    else:
        data = {
            "content": str(content_or_embed),
            "flags": discord_format.FLAG_EPHEMERAL,
            "allowed_mentions": {"parse": []},
        }
    return _json_response(200, {"type": 4, "data": data})


def _extract_user_id(interaction: dict) -> str:
    member = interaction.get("member") or {}
    if isinstance(member, dict) and isinstance(member.get("user"), dict):
        uid = str(member["user"].get("id") or "").strip()
        if uid:
            return uid
    user = interaction.get("user") or {}
    if isinstance(user, dict):
        return str(user.get("id") or "").strip()
    return ""


def _parse_options(data: dict) -> tuple[dict, str]:
    """Return (options_dict, focused_option_name) from interaction data."""
    opts: dict = {}
    focused = ""
    for opt in (data or {}).get("options") or []:
        if not isinstance(opt, dict):
            continue
        name = str(opt.get("name") or "")
        if not name:
            continue
        opts[name] = opt.get("value")
        if opt.get("focused"):
            focused = name
    return opts, focused


def _get_card_index() -> list[dict]:
    """Lazily load and cache the lightweight card index for fast autocomplete."""
    global _cached_card_index
    if _cached_card_index is not None:
        return _cached_card_index
    if os.path.isfile(_BUNDLED_CARD_INDEX):
        try:
            with open(_BUNDLED_CARD_INDEX, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, list):
                _cached_card_index = loaded
                return _cached_card_index
        except Exception as e:
            sys.stderr.write(f"[jolnar-discord] Failed to load bundled card index: {e}\n")
    if not state.ensure_corpus():
        return []
    conn = retrieval.open_db(state.CORPUS_LOCAL)
    try:
        _cached_card_index = retrieval.load_card_index(conn, scope="all")
    finally:
        conn.close()
    return _cached_card_index


def _extract_existing_share_url(interaction: dict) -> str:
    msg = interaction.get("message") or {}
    for row in msg.get("components") or []:
        for comp in (row or {}).get("components") or []:
            if isinstance(comp, dict) and comp.get("style") == 5 and comp.get("url"):
                return str(comp["url"])
    return ""


def _invoke_worker(payload: dict) -> None:
    if not WORKER_FUNCTION_NAME:
        raise RuntimeError("WORKER_FUNCTION_NAME is not configured")
    _get_lambda().invoke(
        FunctionName=WORKER_FUNCTION_NAME,
        InvocationType="Event",
        Payload=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )


def _handle_autocomplete(interaction: dict) -> dict:
    data = interaction.get("data") or {}
    cmd_name = str(data.get("name") or "")
    if cmd_name != "card":
        return _json_response(200, discord_format.format_autocomplete_response([]))
    opts, focused = _parse_options(data)
    if focused and focused != "name":
        return _json_response(200, discord_format.format_autocomplete_response([]))
    query = str(opts.get("name") or "")
    homebrew = bool(opts.get("homebrew", False))
    scope = "homebrew" if homebrew else "official"
    hits = retrieval.autocomplete_cards(_get_card_index(), query, scope=scope, limit=25)
    choices = discord_format.format_card_autocomplete_choices(hits)
    return _json_response(200, discord_format.format_autocomplete_response(choices))


def _handle_component(interaction: dict) -> dict:
    data = interaction.get("data") or {}
    custom_id = str(data.get("custom_id") or "")
    m = _FB_CUSTOM_ID_RE.match(custom_id)
    if not m:
        return _ephemeral_reply("Unknown button action.")
    rating, log_id = m.group(1), m.group(2)
    user_id = _extract_user_id(interaction)
    if not user_id:
        return _ephemeral_reply("Could not identify your Discord user for voting.")

    ok, status, err_msg, counts = state.record_discord_feedback(log_id, rating, user_id)
    if ok:
        share_url = _extract_existing_share_url(interaction)
        new_components = discord_format.build_answer_components(
            log_id,
            share_url,
            vote_counts=counts,
        )
        return _json_response(200, {
            "type": 7,
            "data": {"components": new_components},
        })
    if status == 409:
        return _ephemeral_reply("You have already voted on this answer.")
    return _ephemeral_reply(err_msg or "Could not save your feedback.")


def _handle_card_command(interaction: dict, opts: dict) -> dict:
    query = str(opts.get("name") or "").strip()[:120]
    homebrew = bool(opts.get("homebrew", False))
    private = bool(opts.get("private", False))
    scope = "homebrew" if homebrew else "official"
    if not query:
        return _ephemeral_reply(discord_format.format_error_message("Please provide a card or component name."))
    if not state.ensure_corpus():
        return _ephemeral_reply(discord_format.format_error_message("Card database is temporarily unavailable."))

    conn = retrieval.open_db(state.CORPUS_LOCAL)
    try:
        card = retrieval.resolve_card(conn, query, scope=scope)
    finally:
        conn.close()

    if card is None:
        hint = " Try setting `homebrew: true` if it is a Discordant Stars card." if not homebrew else ""
        return _ephemeral_reply(
            discord_format.format_error_message(f"No card found matching `{query}`.{hint}")
        )

    messages = discord_format.format_card_messages(card, ephemeral=private)
    if len(messages) > 1 and WORKER_FUNCTION_NAME:
        try:
            _invoke_worker({
                "action": "card_overflow",
                "application_id": str(interaction.get("application_id") or ""),
                "token": str(interaction.get("token") or ""),
                "query": str(card["id"]),
                "scope": scope,
                "private": private,
            })
            defer = {"type": 5}
            if private:
                defer["data"] = {"flags": discord_format.FLAG_EPHEMERAL}
            return _json_response(200, defer)
        except Exception as e:
            sys.stderr.write(f"[jolnar-discord] Worker invoke error for card overflow: {e}\n")
    return _json_response(200, {"type": 4, "data": messages[0]})


def _handle_tirules_command(interaction: dict, opts: dict) -> dict:
    question = str(opts.get("question") or "").strip()[:1200]
    if not question:
        return _ephemeral_reply(discord_format.format_error_message("Please provide a rules question."))
    homebrew = bool(opts.get("homebrew", False))
    private = bool(opts.get("private", False))
    scope = "homebrew" if homebrew else "official"
    user_id = _extract_user_id(interaction)
    guild_id = str(interaction.get("guild_id") or "").strip()

    allowed, limit_msg = state.check_and_increment_discord_rate_limit(user_id, guild_id)
    if not allowed:
        return _ephemeral_reply(discord_format.format_error_message(limit_msg))

    try:
        _invoke_worker({
            "action": "tirules",
            "application_id": str(interaction.get("application_id") or ""),
            "token": str(interaction.get("token") or ""),
            "question": question,
            "scope": scope,
            "private": private,
            "user_id": user_id,
            "guild_id": guild_id,
        })
    except Exception as e:
        sys.stderr.write(f"[jolnar-discord] Worker invoke error: {e}\n")
        return _ephemeral_reply(discord_format.format_error_message("Could not start Jol-Nar worker. Please try again."))

    defer: dict = {"type": 5}
    if private:
        defer["data"] = {"flags": discord_format.FLAG_EPHEMERAL}
    return _json_response(200, defer)


def lambda_handler(event: dict, context=None) -> dict:
    """AWS Lambda Function URL entrypoint."""
    http_ctx = ((event or {}).get("requestContext") or {}).get("http") or {}
    method = str(http_ctx.get("method") or (event or {}).get("httpMethod") or "GET").upper()
    path = str(http_ctx.get("path") or (event or {}).get("rawPath") or "/")

    if method == "GET" and path in ("/", "/health"):
        return _json_response(200, {
            "ok": True,
            "has_public_key": bool(state.get_discord_public_key()),
            "has_worker": bool(WORKER_FUNCTION_NAME),
            "card_index_loaded": _cached_card_index is not None,
        })

    if method != "POST":
        return _json_response(405, {"error": "Method not allowed"})

    raw_body_str = (event or {}).get("body") or ""
    if (event or {}).get("isBase64Encoded"):
        try:
            raw_body = base64.b64decode(raw_body_str)
        except Exception:
            return _json_response(400, {"error": "Invalid base64 body"})
    else:
        raw_body = raw_body_str.encode("utf-8") if isinstance(raw_body_str, str) else bytes(raw_body_str)

    if len(raw_body) > MAX_BODY_BYTES:
        return _json_response(413, {"error": "Request body too large"})

    headers_in = {str(k).lower(): str(v) for k, v in ((event or {}).get("headers") or {}).items()}
    sig = headers_in.get("x-signature-ed25519", "")
    ts = headers_in.get("x-signature-timestamp", "")
    pub_key = state.get_discord_public_key()
    if not pub_key or not verify_discord_signature(pub_key, sig, ts, raw_body):
        return _json_response(401, {"error": "Invalid request signature"})

    try:
        interaction = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return _json_response(400, {"error": "Invalid JSON"})

    itype = interaction.get("type")
    if itype == 1:
        return _json_response(200, {"type": 1})
    if itype == 4:
        return _handle_autocomplete(interaction)
    if itype == 3:
        return _handle_component(interaction)
    if itype == 2:
        data = interaction.get("data") or {}
        cmd_name = str(data.get("name") or "")
        opts, _ = _parse_options(data)
        if cmd_name == "card":
            return _handle_card_command(interaction, opts)
        if cmd_name in ("tirules", "jolnar"):
            return _handle_tirules_command(interaction, opts)
        return _ephemeral_reply(discord_format.format_error_message(f"Unknown command: /{cmd_name}"))

    return _json_response(400, {"error": "Unsupported interaction type"})

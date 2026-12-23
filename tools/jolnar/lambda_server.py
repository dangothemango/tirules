#!/usr/bin/env python3
"""Streaming HTTP server for Jol-Nar Rules Bot on AWS Lambda (via Lambda Web Adapter).

Runs behind AWS Lambda Function URL with InvokeMode: RESPONSE_STREAM and
AWS_LWA_INVOKE_MODE=response_stream. Uses pure stdlib + pre-installed boto3.

Guardrails (DynamoDB table STATE_TABLE, PK='pk'):
  - IP rate limit: hourly (IP_HOURLY_LIMIT) and daily (IP_DAILY_LIMIT) using SHA-256 IP hash
  - Hard monthly budget cap: MONTHLY_BUDGET_USD (tracks microdollars spent via Gemini usage)
  - 7-day answer cache keyed by corpus version, scope, thinking level, and normalized question
  - Honeypot field (`website`) & 8 KB body limit
  - Noindex headers on every response
"""
import datetime
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot
import retrieval
import state

PORT = int(os.environ.get("PORT", "8080"))
CORPUS_BUCKET = os.environ.get("CORPUS_BUCKET", "")
CORPUS_KEY = os.environ.get("CORPUS_KEY", "corpus.sqlite")
CORPUS_LOCAL = "/tmp/corpus.sqlite"
CORPUS_VERSION = os.environ.get("CORPUS_VERSION", "v1")
STATE_TABLE = os.environ.get("STATE_TABLE", "")
GEMINI_KEY_PARAM = os.environ.get("GEMINI_KEY_PARAM", "/tirules/jolnar/gemini-api-key")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-helium")
BGG_TOKEN_PARAM = os.environ.get("BGG_TOKEN_PARAM", "/tirules/jolnar/bgg-api-token")
BRAVE_KEY_PARAM = os.environ.get("BRAVE_KEY_PARAM", "/tirules/jolnar/brave-api-key")
TURNSTILE_SECRET_PARAM = os.environ.get("TURNSTILE_SECRET_PARAM", "/tirules/jolnar/turnstile-secret-key")
TURNSTILE_REQUIRED = os.environ.get("TURNSTILE_REQUIRED", "true").strip().lower() in ("1", "true", "yes")
TURNSTILE_ALLOWED_HOSTNAMES = {
    h.strip().lower()
    for h in os.environ.get(
        "TURNSTILE_ALLOWED_HOSTNAMES",
        "tirules2.com,www.tirules2.com,homebrew.tirules2.com",
    ).split(",")
    if h.strip()
}
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MONTHLY_BUDGET_USD = float(os.environ.get("MONTHLY_BUDGET_USD", "200"))
IP_HOURLY_LIMIT = int(os.environ.get("IP_HOURLY_LIMIT", "15"))
IP_DAILY_LIMIT = int(os.environ.get("IP_DAILY_LIMIT", "40"))
CACHE_TTL_SECONDS = 7 * 86400

_s3 = boto3.client("s3")
_ssm = boto3.client("ssm")
_ddb = boto3.client("dynamodb")

_cached_gemini_key: str | None = None
_cached_turnstile_secret: str | None = None
_db_ready = False


def ensure_corpus() -> bool:
    global _db_ready
    ok = state.ensure_corpus(bucket=CORPUS_BUCKET, key=CORPUS_KEY, local_path=CORPUS_LOCAL, s3=_s3)
    if ok:
        _db_ready = True
    return ok


def get_gemini_key() -> str:
    """Lazy-load Gemini API key from SSM; cache ONLY once configured (not UNCONFIGURED)."""
    global _cached_gemini_key
    if _cached_gemini_key:
        return _cached_gemini_key
    val = state.get_gemini_key(param_name=GEMINI_KEY_PARAM, ssm=_ssm)
    if val:
        _cached_gemini_key = val
    return val


def get_turnstile_secret() -> str:
    """Lazy-load Turnstile secret key from SSM; cache ONLY once configured (not UNCONFIGURED)."""
    global _cached_turnstile_secret
    if _cached_turnstile_secret:
        return _cached_turnstile_secret
    val = state.get_ssm_secret(TURNSTILE_SECRET_PARAM, env_var="TURNSTILE_SECRET_KEY", ssm=_ssm)
    if val:
        _cached_turnstile_secret = val
    return val


def get_bgg_token() -> str:
    """Lazy-load BGG XML API2 bearer token from SSM; cached in state once configured."""
    return state.get_bgg_token(param_name=BGG_TOKEN_PARAM, ssm=_ssm)


def get_brave_api_key() -> str:
    """Lazy-load Brave Search API key from SSM; cached in state once configured."""
    return state.get_brave_api_key(param_name=BRAVE_KEY_PARAM, ssm=_ssm)


def verify_turnstile_token(token: str, remote_ip: str) -> tuple[bool, str]:
    """Verify a single-use Cloudflare Turnstile token server-side (fail-closed)."""
    if not TURNSTILE_REQUIRED:
        return True, ""
    if not token or len(token) > 2048:
        return False, "Human verification is required. Please try again."
    secret = get_turnstile_secret()
    if not secret:
        sys.stderr.write("[jolnar] Turnstile secret is not configured; rejecting request\n")
        return False, "Human verification is temporarily unavailable. Please try again later."
    payload = {"secret": secret, "response": token}
    if remote_ip and remote_ip != "unknown":
        payload["remoteip"] = remote_ip
    encoded = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        TURNSTILE_VERIFY_URL,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        sys.stderr.write(f"[jolnar] Turnstile siteverify error: {e}\n")
        return False, "Could not verify human check. Please try again."
    if not data.get("success"):
        codes = data.get("error-codes") or []
        sys.stderr.write(f"[jolnar] Turnstile rejected token: error_codes={codes}\n")
        return False, "Human verification failed or expired. Please try again."
    hostname = str(data.get("hostname") or "").strip().lower()
    if TURNSTILE_ALLOWED_HOSTNAMES and hostname not in TURNSTILE_ALLOWED_HOSTNAMES:
        sys.stderr.write(f"[jolnar] Turnstile hostname mismatch: {hostname!r}\n")
        return False, "Human verification failed (invalid hostname)."
    return True, ""


def _month_key() -> str:
    return state._month_key()


def get_monthly_spend_usd() -> float:
    return state.get_monthly_spend_usd(table=STATE_TABLE, ddb=_ddb)


def record_monthly_spend(cost_usd: float) -> None:
    state.record_monthly_spend(cost_usd, table=STATE_TABLE, ddb=_ddb)


def check_and_increment_rate_limit(client_ip: str) -> tuple[bool, str]:
    return state.check_and_increment_rate_limit(
        client_ip,
        hourly_limit=IP_HOURLY_LIMIT,
        daily_limit=IP_DAILY_LIMIT,
        table=STATE_TABLE,
        ddb=_ddb,
    )


def _cache_key(question: str, scope: str, thinking: str) -> str:
    return state._cache_key(question, scope, thinking, corpus_version=CORPUS_VERSION)


def get_cached_answer(question: str, scope: str, thinking: str) -> dict | None:
    return state.get_cached_answer(
        question, scope, thinking, corpus_version=CORPUS_VERSION, table=STATE_TABLE, ddb=_ddb
    )


def _slim_payload_for_ddb(data: dict) -> str | None:
    return state._slim_payload_for_ddb(data)


def put_cached_answer(question: str, scope: str, thinking: str, result: dict) -> None:
    state.put_cached_answer(
        question, scope, thinking, result, corpus_version=CORPUS_VERSION, table=STATE_TABLE, ddb=_ddb
    )


_SHARE_ID_RE = state._SHARE_ID_RE


def save_shared_answer(result: dict, *, source: str = "web") -> str:
    return state.save_shared_answer(
        result, source=source, model=GEMINI_MODEL, table=STATE_TABLE, ddb=_ddb
    )


def get_shared_answer(share_id: str) -> dict | None:
    return state.get_shared_answer(share_id, table=STATE_TABLE, ddb=_ddb)


MAX_LOG_ANSWER_CHARS = state.MAX_LOG_ANSWER_CHARS


def log_query(
    question: str,
    cost_usd: float,
    *,
    scope: str,
    cached: bool,
    used_web_search: bool,
    result: dict | None = None,
    source: str = "web",
) -> str:
    return state.log_query(
        question,
        cost_usd,
        scope=scope,
        cached=cached,
        used_web_search=used_web_search,
        result=result,
        source=source,
        table=STATE_TABLE,
        ddb=_ddb,
    )


_LOG_ID_RE = state._LOG_ID_RE


def record_feedback(log_id: str, rating: str) -> tuple[bool, int, str]:
    return state.record_feedback(
        log_id, rating, table=STATE_TABLE, ddb=_ddb, client_error=ClientError
    )


def record_discord_feedback(log_id: str, rating: str, user_id: str) -> tuple[bool, int, str, dict]:
    return state.record_discord_feedback(
        log_id, rating, user_id, table=STATE_TABLE, ddb=_ddb, client_error=ClientError
    )


class LambdaBotHandler(http.server.BaseHTTPRequestHandler):
    # HTTP/1.0 avoids chunked-encoding quirks across AWS Lambda Web Adapter response streaming
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[jolnar] " + (fmt % args) + "\n")

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def _send_common_headers(self):
        # Note: CORS headers are injected by Lambda Function URL Cors config (do not duplicate them here).
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self._send_common_headers()
        self.end_headers()
        self.wfile.write(data)

    def _send_sse(self, event: str, payload: dict):
        msg = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        self.wfile.write(msg)
        self.wfile.flush()

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_common_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/status" or path == "/":
            db_ok = os.path.exists(CORPUS_LOCAL) and os.path.getsize(CORPUS_LOCAL) > 0
            has_key = bool(get_gemini_key())
            spent = get_monthly_spend_usd()
            self._send_json(200, {
                "model": GEMINI_MODEL,
                "has_api_key": has_key,
                "db_exists": db_ok,
                "budget_usd": MONTHLY_BUDGET_USD,
                "spent_usd": round(spent, 4),
                "remaining_usd": round(max(0.0, MONTHLY_BUDGET_USD - spent), 4),
                "corpus_version": CORPUS_VERSION,
                "ip_hourly_limit": IP_HOURLY_LIMIT,
                "ip_daily_limit": IP_DAILY_LIMIT,
                "turnstile_required": TURNSTILE_REQUIRED,
                "has_turnstile_secret": bool(get_turnstile_secret()),
                "has_brave_key": bool(get_brave_api_key()),
                "has_bgg_token": bool(get_bgg_token()),
            })
            return

        if path == "/api/answer":
            share_id = (qs.get("id") or [""])[0].strip()
            if not _SHARE_ID_RE.match(share_id):
                self._send_json(400, {"error": "Invalid answer id"})
                return
            saved = get_shared_answer(share_id)
            if saved is None:
                self._send_json(404, {"error": "Saved answer not found"})
                return
            self._send_json(200, saved)
            return

        if path == "/api/cards":
            if not ensure_corpus():
                self._send_json(503, {"error": "Corpus database unavailable"})
                return
            scope = (qs.get("scope") or ["official"])[0]
            if scope not in ("official", "homebrew", "all"):
                scope = "official"
            conn = retrieval.open_db(CORPUS_LOCAL)
            try:
                cards = retrieval.list_all_cards(conn, scope=scope)
            finally:
                conn.close()
            self._send_json(200, {"scope": scope, "count": len(cards), "cards": cards})
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/feedback":
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 1024:
                self._send_json(400, {"error": "Invalid request body length"})
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._send_json(400, {"error": "Invalid JSON body"})
                return
            rating = str(body.get("rating") or "").strip().lower()
            ok, status, err = record_feedback(str(body.get("log_id") or ""), rating)
            if ok:
                self._send_json(200, {"ok": True, "rating": rating})
            else:
                self._send_json(status, {"error": err})
            return

        if parsed.path != "/api/ask":
            self._send_json(404, {"error": "Not found"})
            return

        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 8192:
            self._send_json(400, {"error": "Invalid request body length (max 8 KB)"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        # Honeypot check
        if str(body.get("website") or "").strip():
            self._send_json(400, {"error": "Request rejected"})
            return

        question = str(body.get("question") or "").strip()[:1200]
        if not question:
            self._send_json(400, {"error": "Question is required"})
            return

        # Cloudflare Turnstile verification (fail-closed, before corpus/rate-limit/cache/Gemini)
        turnstile_token = str(body.get("turnstile_token") or "").strip()
        ts_ok, ts_err = verify_turnstile_token(turnstile_token, self._client_ip())
        if not ts_ok:
            self._send_json(403, {"error": ts_err, "turnstile_failed": True})
            return

        scope = "homebrew" if body.get("scope") == "homebrew" else "official"
        dry_run = bool(body.get("dry_run"))
        no_cache = bool(body.get("no_cache"))
        thinking = str(body.get("thinking_level") or "medium")
        if thinking not in ("minimal", "low", "medium", "high"):
            thinking = "medium"

        if not ensure_corpus():
            self._send_json(503, {"error": "Corpus database unavailable"})
            return

        # Begin SSE response stream
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("X-Accel-Buffering", "no")
        self._send_common_headers()
        self.end_headers()

        # Check IP rate limit (protects Lambda against flood spam)
        allowed, limit_msg = check_and_increment_rate_limit(self._client_ip())
        if not allowed:
            self._send_sse("error", {"error": limit_msg})
            return

        if not dry_run:
            if not no_cache:
                cached = get_cached_answer(question, scope, thinking)
                if cached is not None:
                    log_id = log_query(
                        question,
                        0.0,
                        scope=scope,
                        cached=True,
                        used_web_search=bool(cached.get("used_web_search")),
                        result=cached,
                    )
                    cached["log_id"] = log_id
                    self._send_sse("progress", {
                        "stage": "cache",
                        "message": "Serving cached answer ($0.00)…",
                        "elapsed_s": 0.01,
                    })
                    self._send_sse("result", cached)
                    return

            spent = get_monthly_spend_usd()
            if spent >= MONTHLY_BUDGET_USD:
                self._send_sse("error", {
                    "error": f"Monthly budget cap reached (${spent:.2f} / ${MONTHLY_BUDGET_USD:.2f}). Try Dry run or wait until next month."
                })
                return

            api_key = get_gemini_key()
            if not api_key:
                self._send_sse("error", {
                    "error": f"GEMINI_API_KEY is not configured yet in SSM ({GEMINI_KEY_PARAM}). Check 'Dry run' to preview retrieval, or set the SSM parameter to enable live answers."
                })
                return
        else:
            api_key = None

        try:
            res = bot.ask(
                question,
                scope=scope,
                db_path=CORPUS_LOCAL,
                model=GEMINI_MODEL,
                api_key=api_key,
                brave_api_key=get_brave_api_key(),
                bgg_token=get_bgg_token(),
                bgg_cache_get=lambda tid: state.get_cached_bgg_thread(tid, table=STATE_TABLE, ddb=_ddb),
                bgg_cache_put=lambda tid, data: state.put_cached_bgg_thread(tid, data, table=STATE_TABLE, ddb=_ddb),
                dry_run=dry_run,
                thinking_level=thinking,
                on_progress=lambda ev: self._send_sse("progress", ev),
            )
            res["cached"] = False
            if not dry_run:
                cost_usd = float((res.get("cost") or {}).get("total_cost_post_free_usd") or 0.0)
                record_monthly_spend(cost_usd)
                log_id = log_query(
                    question,
                    cost_usd,
                    scope=scope,
                    cached=False,
                    used_web_search=bool(res.get("used_web_search")),
                    result=res,
                )
                # Cache before attaching per-request log_id so cached copies don't share one log row.
                put_cached_answer(question, scope, thinking, res)
                res["log_id"] = log_id
            self._send_sse("result", res)
        except Exception as e:
            sys.stderr.write(f"[jolnar] ERROR during ask: {e}\n")
            self._send_sse("error", {"error": str(e)})


def main():
    ensure_corpus()
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), LambdaBotHandler)
    sys.stderr.write(f"[jolnar] Listening on 0.0.0.0:{PORT} (model={GEMINI_MODEL}, table={STATE_TABLE})\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()

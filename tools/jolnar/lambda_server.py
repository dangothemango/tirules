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

PORT = int(os.environ.get("PORT", "8080"))
CORPUS_BUCKET = os.environ.get("CORPUS_BUCKET", "")
CORPUS_KEY = os.environ.get("CORPUS_KEY", "corpus.sqlite")
CORPUS_LOCAL = "/tmp/corpus.sqlite"
CORPUS_VERSION = os.environ.get("CORPUS_VERSION", "v1")
STATE_TABLE = os.environ.get("STATE_TABLE", "")
GEMINI_KEY_PARAM = os.environ.get("GEMINI_KEY_PARAM", "/tirules/jolnar/gemini-api-key")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-helium")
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
    if _db_ready and os.path.exists(CORPUS_LOCAL) and os.path.getsize(CORPUS_LOCAL) > 0:
        return True
    if not CORPUS_BUCKET:
        return os.path.exists(CORPUS_LOCAL)
    tmp = CORPUS_LOCAL + ".dl"
    try:
        t0 = time.monotonic()
        _s3.download_file(CORPUS_BUCKET, CORPUS_KEY, tmp)
        os.replace(tmp, CORPUS_LOCAL)
        _db_ready = True
        sys.stderr.write(
            f"[jolnar] Downloaded s3://{CORPUS_BUCKET}/{CORPUS_KEY} in {time.monotonic() - t0:.2f}s\n"
        )
        return True
    except Exception as e:
        sys.stderr.write(f"[jolnar] ERROR downloading corpus: {e}\n")
        return False


def get_gemini_key() -> str:
    """Lazy-load Gemini API key from SSM; cache ONLY once configured (not UNCONFIGURED)."""
    global _cached_gemini_key
    if _cached_gemini_key:
        return _cached_gemini_key
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key and env_key != "UNCONFIGURED":
        _cached_gemini_key = env_key
        return env_key
    if not GEMINI_KEY_PARAM:
        return ""
    try:
        resp = _ssm.get_parameter(Name=GEMINI_KEY_PARAM, WithDecryption=True)
        val = (resp.get("Parameter") or {}).get("Value", "").strip()
        if val and val != "UNCONFIGURED":
            _cached_gemini_key = val
            return val
    except ClientError as e:
        sys.stderr.write(f"[jolnar] SSM key read error: {e}\n")
    return ""


def get_turnstile_secret() -> str:
    """Lazy-load Turnstile secret key from SSM; cache ONLY once configured (not UNCONFIGURED)."""
    global _cached_turnstile_secret
    if _cached_turnstile_secret:
        return _cached_turnstile_secret
    env_key = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()
    if env_key and env_key != "UNCONFIGURED":
        _cached_turnstile_secret = env_key
        return env_key
    if not TURNSTILE_SECRET_PARAM:
        return ""
    try:
        resp = _ssm.get_parameter(Name=TURNSTILE_SECRET_PARAM, WithDecryption=True)
        val = (resp.get("Parameter") or {}).get("Value", "").strip()
        if val and val != "UNCONFIGURED":
            _cached_turnstile_secret = val
            return val
    except ClientError as e:
        sys.stderr.write(f"[jolnar] SSM Turnstile secret read error: {e}\n")
    return ""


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
    return "budget#" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")


def get_monthly_spend_usd() -> float:
    if not STATE_TABLE:
        return 0.0
    try:
        resp = _ddb.get_item(TableName=STATE_TABLE, Key={"pk": {"S": _month_key()}})
        item = resp.get("Item") or {}
        micro = int((item.get("spent_microdollars") or {}).get("N", "0"))
        return micro / 1_000_000.0
    except Exception as e:
        sys.stderr.write(f"[jolnar] Budget read error: {e}\n")
        return 0.0


def record_monthly_spend(cost_usd: float) -> None:
    if not STATE_TABLE:
        return
    micro = max(0, int(round(cost_usd * 1_000_000)))
    try:
        _ddb.update_item(
            TableName=STATE_TABLE,
            Key={"pk": {"S": _month_key()}},
            UpdateExpression="ADD spent_microdollars :m, query_count :one",
            ExpressionAttributeValues={
                ":m": {"N": str(micro)},
                ":one": {"N": "1"},
            },
        )
    except Exception as e:
        sys.stderr.write(f"[jolnar] Budget write error: {e}\n")


def check_and_increment_rate_limit(client_ip: str) -> tuple[bool, str]:
    if not STATE_TABLE:
        return True, ""
    ip_hash = hashlib.sha256((client_ip or "unknown").encode("utf-8")).hexdigest()[:24]
    now = datetime.datetime.now(datetime.timezone.utc)
    ttl = int(now.timestamp()) + 2 * 86400
    hour_pk = f"ip#{ip_hash}#{now.strftime('%Y-%m-%d-%H')}"
    day_pk = f"ipday#{ip_hash}#{now.strftime('%Y-%m-%d')}"
    try:
        r_hour = _ddb.update_item(
            TableName=STATE_TABLE,
            Key={"pk": {"S": hour_pk}},
            UpdateExpression="ADD cnt :one SET #t = if_not_exists(#t, :ttl)",
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":one": {"N": "1"}, ":ttl": {"N": str(ttl)}},
            ReturnValues="UPDATED_NEW",
        )
        hour_cnt = int(r_hour["Attributes"]["cnt"]["N"])
        if hour_cnt > IP_HOURLY_LIMIT:
            return False, f"Hourly rate limit reached ({IP_HOURLY_LIMIT} questions/hour). Please try again later."

        r_day = _ddb.update_item(
            TableName=STATE_TABLE,
            Key={"pk": {"S": day_pk}},
            UpdateExpression="ADD cnt :one SET #t = if_not_exists(#t, :ttl)",
            ExpressionAttributeNames={"#t": "ttl"},
            ExpressionAttributeValues={":one": {"N": "1"}, ":ttl": {"N": str(ttl)}},
            ReturnValues="UPDATED_NEW",
        )
        day_cnt = int(r_day["Attributes"]["cnt"]["N"])
        if day_cnt > IP_DAILY_LIMIT:
            return False, f"Daily rate limit reached ({IP_DAILY_LIMIT} questions/day). Please try again tomorrow."
        return True, ""
    except Exception as e:
        sys.stderr.write(f"[jolnar] Rate limit error: {e}\n")
        return True, ""


def _cache_key(question: str, scope: str, thinking: str) -> str:
    norm = re.sub(r"\s+", " ", question.strip().lower())
    qh = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]
    return f"cache#{CORPUS_VERSION}#{scope}#{thinking}#{qh}"


def get_cached_answer(question: str, scope: str, thinking: str) -> dict | None:
    if not STATE_TABLE:
        return None
    pk = _cache_key(question, scope, thinking)
    try:
        resp = _ddb.get_item(TableName=STATE_TABLE, Key={"pk": {"S": pk}})
        item = resp.get("Item") or {}
        if not item:
            return None
        ttl = int((item.get("ttl") or {}).get("N", "0"))
        if ttl and ttl < int(time.time()):
            return None
        raw = (item.get("payload") or {}).get("S", "")
        if not raw:
            return None
        data = json.loads(raw)
        data["cached"] = True
        return data
    except Exception as e:
        sys.stderr.write(f"[jolnar] Cache read error: {e}\n")
        return None


def _slim_payload_for_ddb(data: dict) -> str | None:
    """Serialize data for DynamoDB, trimming bulky retrieved text to stay under the 400 KB limit."""
    payload = json.dumps(data, ensure_ascii=False)
    if len(payload.encode("utf-8")) > 350_000:
        slim = dict(data)
        ret = dict(data.get("retrieved") or {})
        ret["primary"] = [dict(r, content=r["content"][:1200]) for r in ret.get("primary", [])[:8]]
        slim["retrieved"] = ret
        payload = json.dumps(slim, ensure_ascii=False)
    if len(payload.encode("utf-8")) > 380_000:
        slim = dict(data)
        ret = dict(data.get("retrieved") or {})
        ret["primary"] = []
        ret["notes"] = []
        slim["retrieved"] = ret
        payload = json.dumps(slim, ensure_ascii=False)
    if len(payload.encode("utf-8")) > 380_000:
        return None
    return payload


def put_cached_answer(question: str, scope: str, thinking: str, result: dict) -> None:
    if not STATE_TABLE or result.get("dry_run"):
        return
    pk = _cache_key(question, scope, thinking)
    payload = _slim_payload_for_ddb(result)
    if payload is None:
        return
    try:
        _ddb.put_item(
            TableName=STATE_TABLE,
            Item={
                "pk": {"S": pk},
                "payload": {"S": payload},
                "ttl": {"N": str(int(time.time()) + CACHE_TTL_SECONDS)},
            },
        )
    except Exception as e:
        sys.stderr.write(f"[jolnar] Cache write error: {e}\n")


_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,32}$")


def save_shared_answer(result: dict, *, source: str = "web") -> str:
    """Persist a permanent (no TTL) shareable answer record under share#<id>."""
    share_id = secrets.token_urlsafe(16)
    src = "discord" if source == "discord" else "web"
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    answer_markdown = str(result.get("answer_markdown") or "")
    confidence = str(result.get("confidence") or "")
    discord_summary = str(result.get("discord_summary") or "").strip()
    if not discord_summary and answer_markdown:
        discord_summary = bot.compress_for_discord(answer_markdown, confidence=confidence)
    share_doc = {
        "question": str(result.get("question") or ""),
        "scope": "homebrew" if result.get("scope") == "homebrew" else "official",
        "model": str(result.get("model") or GEMINI_MODEL),
        "confidence": confidence,
        "used_web_search": bool(result.get("used_web_search")),
        "uncertainty_reason": str(result.get("uncertainty_reason") or ""),
        "answer_markdown": answer_markdown,
        "discord_summary": discord_summary,
        "cited_sources": result.get("cited_sources") or [],
        "tirules_links": result.get("tirules_links") or [],
        "web_queries": result.get("web_queries") or [],
        "web_sources": result.get("web_sources") or [],
        "elapsed_s": result.get("elapsed_s", 0),
        "cached": bool(result.get("cached")),
        "log_id": str(result.get("log_id") or ""),
        "retrieved": result.get("retrieved") or {"primary": [], "cards": [], "notes": []},
        "source": src,
        "created_at": ts,
    }
    if not STATE_TABLE:
        return share_id
    payload = _slim_payload_for_ddb(share_doc)
    if payload is None:
        return ""
    try:
        _ddb.put_item(
            TableName=STATE_TABLE,
            Item={
                "pk": {"S": f"share#{share_id}"},
                "payload": {"S": payload},
                "ts": {"S": ts},
                "source": {"S": src},
            },
        )
        return share_id
    except Exception as e:
        sys.stderr.write(f"[jolnar] Share save error: {e}\n")
        return ""


def get_shared_answer(share_id: str) -> dict | None:
    """Fetch a saved shared answer by share_id, or None if invalid/missing."""
    sid = str(share_id or "").strip()
    if not _SHARE_ID_RE.match(sid) or not STATE_TABLE:
        return None
    try:
        resp = _ddb.get_item(TableName=STATE_TABLE, Key={"pk": {"S": f"share#{sid}"}})
        item = resp.get("Item") or {}
        raw = (item.get("payload") or {}).get("S", "")
        if not raw:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        data["share_id"] = sid
        return data
    except Exception as e:
        sys.stderr.write(f"[jolnar] Share read error: {e}\n")
        return None


MAX_LOG_ANSWER_CHARS = 24_000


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
    """Log valid query text, cost, and compact answer privately to DynamoDB (no PII/IP, no TTL)."""
    src = "discord" if source == "discord" else "web"
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pk = f"log#{ts}#{os.urandom(8).hex()}"
    cost_str = f"{max(0.0, float(cost_usd)):.6f}"

    answer_markdown = ""
    confidence = ""
    uncertainty_reason = ""
    web_sources_compact: list[dict] = []
    tirules_links_compact: list[dict] = []
    if isinstance(result, dict):
        answer_markdown = str(result.get("answer_markdown") or "").strip()[:MAX_LOG_ANSWER_CHARS]
        confidence = str(result.get("confidence") or "").strip()[:32]
        uncertainty_reason = str(result.get("uncertainty_reason") or "").strip()[:500]
        for s in (result.get("web_sources") or [])[:10]:
            if isinstance(s, dict) and s.get("url"):
                web_sources_compact.append({
                    "title": str(s.get("title") or s["url"])[:160],
                    "url": str(s["url"])[:500],
                })
        for ln in (result.get("tirules_links") or [])[:10]:
            if isinstance(ln, dict) and ln.get("url"):
                tirules_links_compact.append({
                    "title": str(ln.get("title") or ln["url"])[:160],
                    "url": str(ln["url"])[:500],
                    "citations": str(ln.get("citations") or "")[:64],
                })

    sys.stderr.write(
        "[jolnar-log] "
        + json.dumps(
            {
                "log_id": pk,
                "ts": ts,
                "cost_usd": float(cost_str),
                "cached": bool(cached),
                "scope": scope,
                "source": src,
                "used_web_search": bool(used_web_search),
                "confidence": confidence,
                "answer_len": len(answer_markdown),
                "query": question,
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    if not STATE_TABLE:
        return pk
    item = {
        "pk": {"S": pk},
        "ts": {"S": ts},
        "query": {"S": question},
        "cost_usd": {"N": cost_str},
        "cached": {"BOOL": bool(cached)},
        "scope": {"S": scope},
        "source": {"S": src},
        "used_web_search": {"BOOL": bool(used_web_search)},
    }
    if answer_markdown:
        item["answer_markdown"] = {"S": answer_markdown}
    if confidence:
        item["confidence"] = {"S": confidence}
    if uncertainty_reason:
        item["uncertainty_reason"] = {"S": uncertainty_reason}
    if web_sources_compact:
        item["web_sources"] = {"S": json.dumps(web_sources_compact, ensure_ascii=False)}
    if tirules_links_compact:
        item["tirules_links"] = {"S": json.dumps(tirules_links_compact, ensure_ascii=False)}
    try:
        _ddb.put_item(TableName=STATE_TABLE, Item=item)
    except Exception as e:
        sys.stderr.write(f"[jolnar] Query log write error: {e}\n")
    return pk


_LOG_ID_RE = re.compile(r"^log#\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z#[0-9a-f]{6,16}$")


def record_feedback(log_id: str, rating: str) -> tuple[bool, int, str]:
    """Attach a thumbs up/down vote to an existing log#... item in DynamoDB."""
    lid = str(log_id or "").strip()
    rate = str(rating or "").strip().lower()
    if not _LOG_ID_RE.match(lid) or rate not in ("up", "down"):
        return False, 400, "Invalid feedback request"
    fts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(
        "[jolnar-feedback] "
        + json.dumps({"log_id": lid, "rating": rate, "ts": fts})
        + "\n"
    )
    if not STATE_TABLE:
        return True, 200, ""
    try:
        _ddb.update_item(
            TableName=STATE_TABLE,
            Key={"pk": {"S": lid}},
            UpdateExpression="SET feedback = :fb, feedback_ts = :fts",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={
                ":fb": {"S": rate},
                ":fts": {"S": fts},
            },
        )
        return True, 200, ""
    except ClientError as e:
        err_code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", "")
        if err_code == "ConditionalCheckFailedException":
            return False, 404, "Query log not found"
        sys.stderr.write(f"[jolnar] Feedback write error: {e}\n")
        return False, 500, "Could not save feedback"
    except Exception as e:
        sys.stderr.write(f"[jolnar] Feedback write error: {e}\n")
        return False, 500, "Could not save feedback"


def record_discord_feedback(log_id: str, rating: str, user_id: str) -> tuple[bool, int, str, dict]:
    """Record a deduplicated per-user Discord vote and increment feedback_up/feedback_down counts."""
    lid = str(log_id or "").strip()
    rate = str(rating or "").strip().lower()
    uid = str(user_id or "").strip()
    if not _LOG_ID_RE.match(lid) or rate not in ("up", "down") or not uid:
        return False, 400, "Invalid feedback request", {}
    voter_hash = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:16]
    fts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not STATE_TABLE:
        counts = {"up": 1 if rate == "up" else 0, "down": 1 if rate == "down" else 0}
        sys.stderr.write(
            "[jolnar-feedback] "
            + json.dumps({"log_id": lid, "rating": rate, "source": "discord", "counts": counts, "ts": fts})
            + "\n"
        )
        return True, 200, "", counts

    vote_pk = f"vote#{lid}#{voter_hash}"
    try:
        _ddb.put_item(
            TableName=STATE_TABLE,
            Item={
                "pk": {"S": vote_pk},
                "rating": {"S": rate},
                "ts": {"S": fts},
            },
            ConditionExpression="attribute_not_exists(pk)",
        )
    except ClientError as e:
        err_code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", "")
        if err_code == "ConditionalCheckFailedException":
            return False, 409, "You have already voted on this answer.", {}
        sys.stderr.write(f"[jolnar] Discord vote dedup write error: {e}\n")
        return False, 500, "Could not save feedback", {}
    except Exception as e:
        sys.stderr.write(f"[jolnar] Discord vote dedup write error: {e}\n")
        return False, 500, "Could not save feedback", {}

    counter_attr = "feedback_up" if rate == "up" else "feedback_down"
    try:
        resp = _ddb.update_item(
            TableName=STATE_TABLE,
            Key={"pk": {"S": lid}},
            UpdateExpression=f"ADD {counter_attr} :one SET feedback_ts = :fts",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":fts": {"S": fts},
            },
            ReturnValues="ALL_NEW",
        )
        attrs = resp.get("Attributes") or {}
        counts = {
            "up": int((attrs.get("feedback_up") or {}).get("N", "0")),
            "down": int((attrs.get("feedback_down") or {}).get("N", "0")),
        }
        sys.stderr.write(
            "[jolnar-feedback] "
            + json.dumps({"log_id": lid, "rating": rate, "source": "discord", "counts": counts, "ts": fts})
            + "\n"
        )
        return True, 200, "", counts
    except ClientError as e:
        err_code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", "")
        if err_code == "ConditionalCheckFailedException":
            return False, 404, "Query log not found", {}
        sys.stderr.write(f"[jolnar] Discord feedback count write error: {e}\n")
        return False, 500, "Could not save feedback", {}
    except Exception as e:
        sys.stderr.write(f"[jolnar] Discord feedback count write error: {e}\n")
        return False, 500, "Could not save feedback", {}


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

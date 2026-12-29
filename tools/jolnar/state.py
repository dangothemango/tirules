#!/usr/bin/env python3
"""Shared AWS state, S3 corpus, SSM secret, caching, logging, and rate-limiting layer.

Used by:
  - tools/jolnar/lambda_server.py (web /askjolnar Lambda)
  - tools/jolnar/discord_ack.py (Discord Interactions Endpoint Lambda)
  - tools/jolnar/discord_worker.py (Async Discord Worker Lambda)

Uses pure Python stdlib + pre-installed boto3.
"""
import datetime
import hashlib
import json
import os
import re
import secrets
import sys
import time

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:  # pragma: no cover - optional for pure-stdlib CLI tools
    boto3 = None
    ClientError = Exception

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot

CORPUS_BUCKET = os.environ.get("CORPUS_BUCKET", "")
CORPUS_KEY = os.environ.get("CORPUS_KEY", "corpus.sqlite")
CORPUS_LOCAL = os.environ.get("CORPUS_LOCAL", "/tmp/corpus.sqlite")
CORPUS_VERSION = os.environ.get("CORPUS_VERSION", "v1")
STATE_TABLE = os.environ.get("STATE_TABLE", "")

GEMINI_KEY_PARAM = os.environ.get("GEMINI_KEY_PARAM", "/tirules/jolnar/gemini-api-key")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-helium")
DISCORD_PUBLIC_KEY_PARAM = os.environ.get("DISCORD_PUBLIC_KEY_PARAM", "/tirules/jolnar/discord-public-key")
DISCORD_APP_ID_PARAM = os.environ.get("DISCORD_APP_ID_PARAM", "/tirules/jolnar/discord-app-id")
DISCORD_BOT_TOKEN_PARAM = os.environ.get("DISCORD_BOT_TOKEN_PARAM", "/tirules/jolnar/discord-bot-token")
BGG_TOKEN_PARAM = os.environ.get("BGG_TOKEN_PARAM", "/tirules/jolnar/bgg-api-token")
BRAVE_KEY_PARAM = os.environ.get("BRAVE_KEY_PARAM", "/tirules/jolnar/brave-api-key")

MONTHLY_BUDGET_USD = float(os.environ.get("MONTHLY_BUDGET_USD", "200"))
IP_HOURLY_LIMIT = int(os.environ.get("IP_HOURLY_LIMIT", "15"))
IP_DAILY_LIMIT = int(os.environ.get("IP_DAILY_LIMIT", "40"))
DISCORD_USER_HOURLY_LIMIT = int(os.environ.get("DISCORD_USER_HOURLY_LIMIT", "15"))
DISCORD_USER_DAILY_LIMIT = int(os.environ.get("DISCORD_USER_DAILY_LIMIT", "40"))
DISCORD_GUILD_DAILY_LIMIT = int(os.environ.get("DISCORD_GUILD_DAILY_LIMIT", "500"))

CACHE_TTL_SECONDS = 7 * 86400
BGG_CACHE_TTL_SECONDS = 14 * 86400
MAX_LOG_ANSWER_CHARS = 24_000

_LOG_ID_RE = re.compile(r"^log#\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z#[0-9a-f]{6,16}$")
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,32}$")
_BGG_THREAD_ID_RE = re.compile(r"^\d{1,12}$")

_s3 = None
_ssm = None
_ddb = None
_secret_cache: dict[str, str] = {}
_db_ready = False


def _get_s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def _get_ssm():
    global _ssm
    if _ssm is None:
        _ssm = boto3.client("ssm")
    return _ssm


def _get_ddb():
    global _ddb
    if _ddb is None:
        _ddb = boto3.client("dynamodb")
    return _ddb


def ensure_corpus(
    *,
    bucket: str | None = None,
    key: str | None = None,
    local_path: str | None = None,
    s3=None,
) -> bool:
    """Download corpus.sqlite from S3 into local_path once per warm container."""
    global _db_ready
    eff_bucket = CORPUS_BUCKET if bucket is None else bucket
    eff_key = CORPUS_KEY if key is None else key
    eff_local = CORPUS_LOCAL if local_path is None else local_path

    if _db_ready and os.path.exists(eff_local) and os.path.getsize(eff_local) > 0:
        return True
    if not eff_bucket:
        return os.path.exists(eff_local) and os.path.getsize(eff_local) > 0

    tmp = eff_local + ".dl"
    try:
        t0 = time.monotonic()
        (s3 or _get_s3()).download_file(eff_bucket, eff_key, tmp)
        os.replace(tmp, eff_local)
        _db_ready = True
        sys.stderr.write(
            f"[jolnar] Downloaded s3://{eff_bucket}/{eff_key} in {time.monotonic() - t0:.2f}s\n"
        )
        return True
    except Exception as e:
        sys.stderr.write(f"[jolnar] ERROR downloading corpus: {e}\n")
        return False


def get_ssm_secret(param_name: str, env_var: str = "", *, ssm=None, cache_key: str = "") -> str:
    """Lazy-load a secret from env or SSM; cache ONLY once configured (not UNCONFIGURED)."""
    ck = cache_key or f"{env_var}|{param_name}"
    if ck in _secret_cache and _secret_cache[ck]:
        return _secret_cache[ck]
    if env_var:
        env_val = os.environ.get(env_var, "").strip()
        if env_val and env_val != "UNCONFIGURED":
            _secret_cache[ck] = env_val
            return env_val
    if not param_name:
        return ""
    try:
        resp = (ssm or _get_ssm()).get_parameter(Name=param_name, WithDecryption=True)
        val = (resp.get("Parameter") or {}).get("Value", "").strip()
        if val and val != "UNCONFIGURED":
            _secret_cache[ck] = val
            return val
    except ClientError as e:
        sys.stderr.write(f"[jolnar] SSM read error ({param_name}): {e}\n")
    except Exception as e:
        sys.stderr.write(f"[jolnar] SSM read error ({param_name}): {e}\n")
    return ""


def get_gemini_key(*, param_name: str | None = None, ssm=None) -> str:
    return get_ssm_secret(
        GEMINI_KEY_PARAM if param_name is None else param_name,
        env_var="GEMINI_API_KEY",
        ssm=ssm,
    )


def get_discord_public_key(*, param_name: str | None = None, ssm=None) -> str:
    return get_ssm_secret(
        DISCORD_PUBLIC_KEY_PARAM if param_name is None else param_name,
        env_var="DISCORD_PUBLIC_KEY",
        ssm=ssm,
    )


def get_discord_app_id(*, param_name: str | None = None, ssm=None) -> str:
    return get_ssm_secret(
        DISCORD_APP_ID_PARAM if param_name is None else param_name,
        env_var="DISCORD_APP_ID",
        ssm=ssm,
    )


def get_discord_bot_token(*, param_name: str | None = None, ssm=None) -> str:
    return get_ssm_secret(
        DISCORD_BOT_TOKEN_PARAM if param_name is None else param_name,
        env_var="DISCORD_BOT_TOKEN",
        ssm=ssm,
    )


def get_bgg_token(*, param_name: str | None = None, ssm=None) -> str:
    return get_ssm_secret(
        BGG_TOKEN_PARAM if param_name is None else param_name,
        env_var="BGG_API_TOKEN",
        ssm=ssm,
    )


def get_brave_api_key(*, param_name: str | None = None, ssm=None) -> str:
    return get_ssm_secret(
        BRAVE_KEY_PARAM if param_name is None else param_name,
        env_var="BRAVE_API_KEY",
        ssm=ssm,
    )


def _month_key() -> str:
    return "budget#" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")


def get_monthly_spend_usd(*, table: str | None = None, ddb=None) -> float:
    eff_table = STATE_TABLE if table is None else table
    if not eff_table:
        return 0.0
    try:
        resp = (ddb or _get_ddb()).get_item(TableName=eff_table, Key={"pk": {"S": _month_key()}})
        item = resp.get("Item") or {}
        micro = int((item.get("spent_microdollars") or {}).get("N", "0"))
        return micro / 1_000_000.0
    except Exception as e:
        sys.stderr.write(f"[jolnar] Budget read error: {e}\n")
        return 0.0


def record_monthly_spend(cost_usd: float, *, table: str | None = None, ddb=None) -> None:
    eff_table = STATE_TABLE if table is None else table
    if not eff_table:
        return
    micro = max(0, int(round(cost_usd * 1_000_000)))
    try:
        resp = (ddb or _get_ddb()).update_item(
            TableName=eff_table,
            Key={"pk": {"S": _month_key()}},
            UpdateExpression="ADD spent_microdollars :m, query_count :one",
            ExpressionAttributeValues={
                ":m": {"N": str(micro)},
                ":one": {"N": "1"},
            },
            ReturnValues="UPDATED_NEW",
        )
    except Exception as e:
        sys.stderr.write(f"[jolnar] Budget write error: {e}\n")
        emit_spend_metrics(micro / 1_000_000.0, None)
        return
    try:
        month_micro = int(resp["Attributes"]["spent_microdollars"]["N"])
    except (KeyError, TypeError, ValueError):
        month_micro = None
    emit_spend_metrics(micro / 1_000_000.0, None if month_micro is None else month_micro / 1_000_000.0)


METRICS_NAMESPACE = "tirules/JolNar"


def emit_spend_metrics(cost_usd: float, month_to_date_usd: float | None) -> None:
    """Write one CloudWatch Embedded Metric Format line; Lambda turns it into metrics for the alarms
    in tools/aws/monitoring.yaml (GeminiSpendUsd per answer, MonthToDateSpendUsd after it)."""
    metrics = [{"Name": "GeminiSpendUsd", "Unit": "None"}]
    line = {"GeminiSpendUsd": round(max(0.0, cost_usd), 6)}
    if month_to_date_usd is not None:
        metrics.append({"Name": "MonthToDateSpendUsd", "Unit": "None"})
        line["MonthToDateSpendUsd"] = round(month_to_date_usd, 6)
    line["_aws"] = {
        "Timestamp": int(time.time() * 1000),
        "CloudWatchMetrics": [{"Namespace": METRICS_NAMESPACE, "Dimensions": [[]], "Metrics": metrics}],
    }
    sys.stdout.write(json.dumps(line) + "\n")
    sys.stdout.flush()


def _incr_counter(ddb_client, table: str, pk: str, ttl: int) -> int:
    resp = ddb_client.update_item(
        TableName=table,
        Key={"pk": {"S": pk}},
        UpdateExpression="ADD cnt :one SET #t = if_not_exists(#t, :ttl)",
        ExpressionAttributeNames={"#t": "ttl"},
        ExpressionAttributeValues={":one": {"N": "1"}, ":ttl": {"N": str(ttl)}},
        ReturnValues="UPDATED_NEW",
    )
    return int(resp["Attributes"]["cnt"]["N"])


def check_and_increment_rate_limit(
    client_ip: str,
    *,
    hourly_limit: int | None = None,
    daily_limit: int | None = None,
    table: str | None = None,
    ddb=None,
) -> tuple[bool, str]:
    """Enforce web IP hourly/daily rate limits using hashed IP keys."""
    eff_table = STATE_TABLE if table is None else table
    if not eff_table:
        return True, ""
    h_lim = IP_HOURLY_LIMIT if hourly_limit is None else hourly_limit
    d_lim = IP_DAILY_LIMIT if daily_limit is None else daily_limit
    ip_hash = hashlib.sha256((client_ip or "unknown").encode("utf-8")).hexdigest()[:24]
    now = datetime.datetime.now(datetime.timezone.utc)
    ttl = int(now.timestamp()) + 2 * 86400
    hour_pk = f"ip#{ip_hash}#{now.strftime('%Y-%m-%d-%H')}"
    day_pk = f"ipday#{ip_hash}#{now.strftime('%Y-%m-%d')}"
    ddb_client = ddb or _get_ddb()
    try:
        if _incr_counter(ddb_client, eff_table, hour_pk, ttl) > h_lim:
            return False, f"Hourly rate limit reached ({h_lim} questions/hour). Please try again later."
        if _incr_counter(ddb_client, eff_table, day_pk, ttl) > d_lim:
            return False, f"Daily rate limit reached ({d_lim} questions/day). Please try again tomorrow."
        return True, ""
    except Exception as e:
        sys.stderr.write(f"[jolnar] Rate limit error: {e}\n")
        return True, ""


def check_and_increment_discord_rate_limit(
    user_id: str,
    guild_id: str = "",
    *,
    user_hourly_limit: int | None = None,
    user_daily_limit: int | None = None,
    guild_daily_limit: int | None = None,
    table: str | None = None,
    ddb=None,
) -> tuple[bool, str]:
    """Enforce Discord per-user hourly/daily and per-server daily rate limits (hashed IDs)."""
    eff_table = STATE_TABLE if table is None else table
    if not eff_table:
        return True, ""
    uh_lim = DISCORD_USER_HOURLY_LIMIT if user_hourly_limit is None else user_hourly_limit
    ud_lim = DISCORD_USER_DAILY_LIMIT if user_daily_limit is None else user_daily_limit
    gd_lim = DISCORD_GUILD_DAILY_LIMIT if guild_daily_limit is None else guild_daily_limit

    uid_hash = hashlib.sha256((user_id or "unknown").encode("utf-8")).hexdigest()[:24]
    now = datetime.datetime.now(datetime.timezone.utc)
    ttl = int(now.timestamp()) + 2 * 86400
    hour_str = now.strftime("%Y-%m-%d-%H")
    day_str = now.strftime("%Y-%m-%d")
    ddb_client = ddb or _get_ddb()
    try:
        if _incr_counter(ddb_client, eff_table, f"duser#{uid_hash}#{hour_str}", ttl) > uh_lim:
            return False, f"Hourly limit reached ({uh_lim} questions/hour per user). Please try again later."
        if _incr_counter(ddb_client, eff_table, f"duserday#{uid_hash}#{day_str}", ttl) > ud_lim:
            return False, f"Daily limit reached ({ud_lim} questions/day per user). Please try again tomorrow."
        gid = str(guild_id or "").strip()
        if gid:
            gid_hash = hashlib.sha256(gid.encode("utf-8")).hexdigest()[:24]
            if _incr_counter(ddb_client, eff_table, f"dguild#{gid_hash}#{day_str}", ttl) > gd_lim:
                return False, f"This server has reached its daily limit ({gd_lim} questions/day). Please try again tomorrow."
        return True, ""
    except Exception as e:
        sys.stderr.write(f"[jolnar] Discord rate limit error: {e}\n")
        return True, ""


_CACHE_FILLER_WORDS = frozenset({
    "a", "an", "the", "please", "hey", "hi", "hello", "basically",
    "actually", "really", "just", "simply", "literally", "still", "already", "ti4",
})

_CACHE_CONTRACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bcan't\b"), "cannot"),
    (re.compile(r"\bwon't\b"), "will not"),
    (re.compile(r"\bdon't\b"), "do not"),
    (re.compile(r"\bdoesn't\b"), "does not"),
    (re.compile(r"\bdidn't\b"), "did not"),
    (re.compile(r"\bisn't\b"), "is not"),
    (re.compile(r"\baren't\b"), "are not"),
    (re.compile(r"\bwasn't\b"), "was not"),
    (re.compile(r"\bweren't\b"), "were not"),
    (re.compile(r"\bhasn't\b"), "has not"),
    (re.compile(r"\bhaven't\b"), "have not"),
    (re.compile(r"\bwouldn't\b"), "would not"),
    (re.compile(r"\bcouldn't\b"), "could not"),
    (re.compile(r"\bshouldn't\b"), "should not"),
    (re.compile(r"\bit's\b"), "it is"),
    (re.compile(r"\bthat's\b"), "that is"),
    (re.compile(r"\bwhat's\b"), "what is"),
    (re.compile(r"\bi'm\b"), "i am"),
    (re.compile(r"\byou're\b"), "you are"),
    (re.compile(r"\bthey're\b"), "they are"),
]


def normalize_question_for_cache(question: str) -> str:
    """Canonicalize trivial phrasing while preserving token order and all rules-critical words."""
    raw = str(question or "").strip().lower()
    s = (
        raw.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    for pat, repl in _CACHE_CONTRACTIONS:
        s = pat.sub(repl, s)
    s = re.sub(r"'s\b", "", s)
    s = re.sub(r"[^a-z0-9\-]+", " ", s)
    tokens = []
    for tok in s.split():
        cleaned = tok.strip("-")
        if not cleaned or cleaned in _CACHE_FILLER_WORDS:
            continue
        tokens.append(cleaned)
    if not tokens:
        return re.sub(r"\s+", " ", raw)
    return " ".join(tokens)


def _cache_key(question: str, scope: str, thinking: str, *, corpus_version: str | None = None) -> str:
    cv = CORPUS_VERSION if corpus_version is None else corpus_version
    norm = normalize_question_for_cache(question)
    qh = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:32]
    return f"cache#{cv}#{scope}#{thinking}#{qh}"


def get_cached_answer(
    question: str,
    scope: str,
    thinking: str,
    *,
    corpus_version: str | None = None,
    table: str | None = None,
    ddb=None,
) -> dict | None:
    eff_table = STATE_TABLE if table is None else table
    if not eff_table:
        return None
    pk = _cache_key(question, scope, thinking, corpus_version=corpus_version)
    try:
        resp = (ddb or _get_ddb()).get_item(TableName=eff_table, Key={"pk": {"S": pk}})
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


def put_cached_answer(
    question: str,
    scope: str,
    thinking: str,
    result: dict,
    *,
    corpus_version: str | None = None,
    table: str | None = None,
    ddb=None,
) -> None:
    eff_table = STATE_TABLE if table is None else table
    if not eff_table or result.get("dry_run"):
        return
    pk = _cache_key(question, scope, thinking, corpus_version=corpus_version)
    payload = _slim_payload_for_ddb(result)
    if payload is None:
        return
    try:
        (ddb or _get_ddb()).put_item(
            TableName=eff_table,
            Item={
                "pk": {"S": pk},
                "payload": {"S": payload},
                "ttl": {"N": str(int(time.time()) + CACHE_TTL_SECONDS)},
            },
        )
    except Exception as e:
        sys.stderr.write(f"[jolnar] Cache write error: {e}\n")


def get_cached_bgg_thread(thread_id: str, *, table: str | None = None, ddb=None) -> dict | None:
    """Read a cached parsed BGG thread record under bgg#<thread_id>."""
    eff_table = STATE_TABLE if table is None else table
    tid = str(thread_id or "").strip()
    if not eff_table or not _BGG_THREAD_ID_RE.match(tid):
        return None
    try:
        resp = (ddb or _get_ddb()).get_item(TableName=eff_table, Key={"pk": {"S": f"bgg#{tid}"}})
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
        return data if isinstance(data, dict) else None
    except Exception as e:
        sys.stderr.write(f"[jolnar] BGG cache read error ({tid}): {e}\n")
        return None


def put_cached_bgg_thread(thread_id: str, thread_data: dict, *, table: str | None = None, ddb=None) -> None:
    """Cache a parsed BGG thread record under bgg#<thread_id> with a 14-day TTL."""
    eff_table = STATE_TABLE if table is None else table
    tid = str(thread_id or "").strip()
    if not eff_table or not _BGG_THREAD_ID_RE.match(tid) or not isinstance(thread_data, dict):
        return
    payload = json.dumps(thread_data, ensure_ascii=False)
    if len(payload.encode("utf-8")) > 350_000:
        return
    try:
        (ddb or _get_ddb()).put_item(
            TableName=eff_table,
            Item={
                "pk": {"S": f"bgg#{tid}"},
                "payload": {"S": payload},
                "ttl": {"N": str(int(time.time()) + BGG_CACHE_TTL_SECONDS)},
            },
        )
    except Exception as e:
        sys.stderr.write(f"[jolnar] BGG cache write error ({tid}): {e}\n")


def save_shared_answer(
    result: dict,
    *,
    source: str = "web",
    model: str | None = None,
    table: str | None = None,
    ddb=None,
) -> str:
    """Persist a permanent (no TTL) shareable answer record under share#<id>."""
    eff_table = STATE_TABLE if table is None else table
    eff_model = GEMINI_MODEL if model is None else model
    share_id = secrets.token_urlsafe(16)
    src = "discord" if source == "discord" else "web"
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    answer_markdown = str(result.get("answer_markdown") or "")
    confidence = str(result.get("confidence") or "")
    discord_summary = str(result.get("discord_summary") or "").strip()
    if not discord_summary and answer_markdown:
        discord_summary = bot.compress_for_discord(
            answer_markdown, confidence=confidence, confidence_text=str(result.get("confidence_text") or "")
        )
    share_doc = {
        "question": str(result.get("question") or ""),
        "scope": "homebrew" if result.get("scope") == "homebrew" else "official",
        "homebrew_hint": bool(result.get("homebrew_hint")),
        "model": str(result.get("model") or eff_model),
        "confidence": confidence,
        "confidence_score": result.get("confidence_score"),
        "confidence_text": str(result.get("confidence_text") or ""),
        "confidence_parts": result.get("confidence_parts") or [],
        "used_web_search": bool(result.get("used_web_search")),
        "uncertainty_reason": str(result.get("uncertainty_reason") or ""),
        "answer_markdown": answer_markdown,
        "discord_summary": discord_summary,
        "counterarguments": result.get("counterarguments") or [],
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
    if not eff_table:
        return share_id
    payload = _slim_payload_for_ddb(share_doc)
    if payload is None:
        return ""
    try:
        (ddb or _get_ddb()).put_item(
            TableName=eff_table,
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


def get_shared_answer(share_id: str, *, table: str | None = None, ddb=None) -> dict | None:
    """Fetch a saved shared answer by share_id, or None if invalid/missing."""
    eff_table = STATE_TABLE if table is None else table
    sid = str(share_id or "").strip()
    if not _SHARE_ID_RE.match(sid) or not eff_table:
        return None
    try:
        resp = (ddb or _get_ddb()).get_item(TableName=eff_table, Key={"pk": {"S": f"share#{sid}"}})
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


def log_query(
    question: str,
    cost_usd: float,
    *,
    scope: str,
    cached: bool,
    used_web_search: bool,
    result: dict | None = None,
    source: str = "web",
    table: str | None = None,
    ddb=None,
) -> str:
    """Log valid query text, cost, and compact answer privately to DynamoDB (no PII/IP, no TTL)."""
    eff_table = STATE_TABLE if table is None else table
    src = "discord" if source == "discord" else "web"
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pk = f"log#{ts}#{os.urandom(8).hex()}"
    cost_str = f"{max(0.0, float(cost_usd)):.6f}"

    answer_markdown = ""
    confidence = ""
    confidence_text = ""
    uncertainty_reason = ""
    web_sources_compact: list[dict] = []
    tirules_links_compact: list[dict] = []
    if isinstance(result, dict):
        # Counterarguments are shown in their own panel, so add them back here for answer audits
        counterarguments = bot.format_counterarguments(result.get("counterarguments") or [])
        answer_markdown = "\n\n".join(
            t for t in (str(result.get("answer_markdown") or "").strip(), counterarguments) if t
        )[:MAX_LOG_ANSWER_CHARS]
        confidence = str(result.get("confidence") or "").strip()[:32]
        confidence_text = str(result.get("confidence_text") or "").strip()[:64]
        conf_parts = result.get("confidence_parts") or []
        if conf_parts:
            confidence_text += " (" + ", ".join(f"{p['part']}: {p['score']}" for p in conf_parts)[:120] + ")"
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
    if not eff_table:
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
        "corpus_version": {"S": CORPUS_VERSION},
    }
    if answer_markdown:
        item["answer_markdown"] = {"S": answer_markdown}
    if confidence:
        item["confidence"] = {"S": confidence}
    if confidence_text:
        item["confidence_text"] = {"S": confidence_text}
    if uncertainty_reason:
        item["uncertainty_reason"] = {"S": uncertainty_reason}
    if web_sources_compact:
        item["web_sources"] = {"S": json.dumps(web_sources_compact, ensure_ascii=False)}
    if tirules_links_compact:
        item["tirules_links"] = {"S": json.dumps(tirules_links_compact, ensure_ascii=False)}
    try:
        (ddb or _get_ddb()).put_item(TableName=eff_table, Item=item)
    except Exception as e:
        sys.stderr.write(f"[jolnar] Query log write error: {e}\n")
    return pk


def record_feedback(
    log_id: str,
    rating: str,
    *,
    table: str | None = None,
    ddb=None,
    client_error=None,
) -> tuple[bool, int, str]:
    """Attach a web thumbs up/down vote to an existing log#... item in DynamoDB."""
    eff_table = STATE_TABLE if table is None else table
    err_cls = ClientError if client_error is None else client_error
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
    if not eff_table:
        return True, 200, ""
    try:
        (ddb or _get_ddb()).update_item(
            TableName=eff_table,
            Key={"pk": {"S": lid}},
            UpdateExpression="SET feedback = :fb, feedback_ts = :fts",
            ConditionExpression="attribute_exists(pk)",
            ExpressionAttributeValues={
                ":fb": {"S": rate},
                ":fts": {"S": fts},
            },
        )
        return True, 200, ""
    except err_cls as e:
        err_code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", "")
        if err_code == "ConditionalCheckFailedException":
            return False, 404, "Query log not found"
        sys.stderr.write(f"[jolnar] Feedback write error: {e}\n")
        return False, 500, "Could not save feedback"
    except Exception as e:
        sys.stderr.write(f"[jolnar] Feedback write error: {e}\n")
        return False, 500, "Could not save feedback"


def record_discord_feedback(
    log_id: str,
    rating: str,
    user_id: str,
    *,
    table: str | None = None,
    ddb=None,
    client_error=None,
) -> tuple[bool, int, str, dict]:
    """Record a deduplicated per-user Discord vote and increment feedback_up/feedback_down counts."""
    eff_table = STATE_TABLE if table is None else table
    err_cls = ClientError if client_error is None else client_error
    lid = str(log_id or "").strip()
    rate = str(rating or "").strip().lower()
    uid = str(user_id or "").strip()
    if not _LOG_ID_RE.match(lid) or rate not in ("up", "down") or not uid:
        return False, 400, "Invalid feedback request", {}
    voter_hash = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:16]
    fts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not eff_table:
        counts = {"up": 1 if rate == "up" else 0, "down": 1 if rate == "down" else 0}
        sys.stderr.write(
            "[jolnar-feedback] "
            + json.dumps({"log_id": lid, "rating": rate, "source": "discord", "counts": counts, "ts": fts})
            + "\n"
        )
        return True, 200, "", counts

    ddb_client = ddb or _get_ddb()
    vote_pk = f"vote#{lid}#{voter_hash}"
    try:
        ddb_client.put_item(
            TableName=eff_table,
            Item={
                "pk": {"S": vote_pk},
                "rating": {"S": rate},
                "ts": {"S": fts},
            },
            ConditionExpression="attribute_not_exists(pk)",
        )
    except err_cls as e:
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
        resp = ddb_client.update_item(
            TableName=eff_table,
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
    except err_cls as e:
        err_code = ((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", "")
        if err_code == "ConditionalCheckFailedException":
            return False, 404, "Query log not found", {}
        sys.stderr.write(f"[jolnar] Discord feedback count write error: {e}\n")
        return False, 500, "Could not save feedback", {}
    except Exception as e:
        sys.stderr.write(f"[jolnar] Discord feedback count write error: {e}\n")
        return False, 500, "Could not save feedback", {}

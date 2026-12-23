#!/usr/bin/env python3
"""Self-contained unit tests for Jol-Nar Rules Bot (pure stdlib unittest).

Requires no AWS credentials, no Gemini API key, no network access, and no
pre-built scratch/jolnar/corpus.sqlite file.

Run:
    python3 -m unittest -v tools/jolnar/test_jolnar.py
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock

JOLNAR_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(JOLNAR_DIR))
if JOLNAR_DIR not in sys.path:
    sys.path.insert(0, JOLNAR_DIR)

# Stub boto3/botocore only if absent so lambda_server imports cleanly in minimal CI/local Python.
if "boto3" not in sys.modules:
    b3 = types.ModuleType("boto3")
    b3.client = lambda *a, **kw: mock.MagicMock()
    sys.modules["boto3"] = b3
if "botocore.exceptions" not in sys.modules:
    bc = types.ModuleType("botocore")
    bce = types.ModuleType("botocore.exceptions")
    bce.ClientError = Exception
    sys.modules["botocore"] = bc
    sys.modules["botocore.exceptions"] = bce

import bot  # noqa: E402
import build_corpus  # noqa: E402
import lambda_server  # noqa: E402
import retrieval  # noqa: E402
import view_logs  # noqa: E402


def _make_sample_db(path: str) -> dict[str, int]:
    """Create a tiny SQLite FTS5 corpus matching build_corpus.py's schema."""
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE chunks (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            scope TEXT NOT NULL,
            is_proof INTEGER NOT NULL,
            source_id TEXT NOT NULL,
            source_name TEXT NOT NULL,
            authority_rank INTEGER NOT NULL,
            title TEXT NOT NULL,
            section TEXT NOT NULL,
            url TEXT NOT NULL,
            citations TEXT NOT NULL DEFAULT '',
            removed INTEGER NOT NULL DEFAULT 0,
            chunk_index INTEGER NOT NULL,
            content TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE chunks_fts USING fts5(
            title, section, content,
            content='chunks',
            content_rowid='id',
            tokenize='porter unicode61'
        )
        """
    )
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta (key, value) VALUES ('built_at', 'test')")

    rows = [
        # Official primary source
        (
            "primary_source", "official", 1, "1", "Living Rules Reference v2.0", 3,
            "PDS", "63.4 PDS", "https://example.com/lrr", "", 0, 0,
            "If a player's PDS is ever on a planet that does not contain any of their own ground forces and contains a unit that belongs to another player, that PDS is destroyed.",
        ),
        # Official primary source adjacent chunk
        (
            "primary_source", "official", 1, "1", "Living Rules Reference v2.0", 3,
            "PDS", "63.5 PDS", "https://example.com/lrr", "", 0, 1,
            "A player may place a PDS unit on a planet they control using the Construction strategy card.",
        ),
        # Official active card ("Trade" must not be skipped)
        (
            "card_text", "official", 1, "card", "Official Card & Component Text", 2,
            "Trade", "strategy_cards | base", "", "base", 0, 0,
            "Primary: Gain 3 trade goods. Replenish commodities. Choose any number of other players. Those players use the secondary ability of this strategy card without spending a command token.",
        ),
        # Official active vs superseded card
        (
            "card_text", "official", 1, "card", "Official Card & Component Text", 2,
            "X-89 Bacterial Weapon \u03a9\u03a9", "technologies | thunders_edge", "", "te", 0, 0,
            "Double the hits produced by your units' BOMBARDMENT and ground combat rolls.",
        ),
        (
            "card_text", "official", 1, "card", "Official Card & Component Text", 2,
            "X-89 Bacterial Weapon", "technologies | base", "", "base", 1, 0,
            "ACTION: Exhaust this card and choose 1 planet in a system that contains 1 or more of your ships.",
        ),
        # Official card with curly apostrophe
        (
            "card_text", "official", 1, "card", "Official Card & Component Text", 2,
            "Dok \u2019N Pic\u2019s Salvage Yard", "planets | thunders_edge", "", "te", 0, 0,
            "Attach action cards to this planet card when exploring.",
        ),
        # Official site note (is_proof=0)
        (
            "site_note", "official", 0, "site", "tirules2.com notes (reference only)", 7,
            "PDS", "Notes", "https://tirules2.com/R_pds#:~:text=PDS", "1", 0, 0,
            "A lone PDS still resolves Space Cannon Defense before being destroyed during Establish Control.",
        ),
        # Homebrew card (Discordant Stars)
        (
            "card_text", "homebrew", 0, "homebrew_card", "Discordant Stars Card Text (Homebrew)", 8,
            "Industry Secrets", "promissory_notes | ds | Shipwrights of Axis (axis)", "", "ds", 0, 0,
            "When you place a Shipwrights of Axis space dock, increase its PRODUCTION value by 2.",
        ),
        # Homebrew note (Discordant Stars)
        (
            "homebrew_note", "homebrew", 0, "homebrew_site", "homebrew.tirules2.com notes (unofficial)", 9,
            "Shipwrights of Axis", "Notes", "https://homebrew.tirules2.com/F_axis#:~:text=Industry", "*", 0, 0,
            "Industry Secrets interacts with Production value when placing space docks.",
        ),
    ]
    conn.executemany(
        """
        INSERT INTO chunks
            (kind, scope, is_proof, source_id, source_name, authority_rank,
             title, section, url, citations, removed, chunk_index, content)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
    conn.commit()
    ids = {
        f"{r[0]}:{r[1]}": r[2]
        for r in conn.execute("SELECT kind, title, id FROM chunks ORDER BY id DESC").fetchall()
    }
    conn.close()
    return ids


class TestRetrievalAndIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test_corpus.sqlite")
        self.ids = _make_sample_db(self.db_path)
        self.conn = retrieval.open_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_official_scope_never_returns_homebrew(self):
        q = "Industry Secrets Shipwrights of Axis Production value"
        self.assertEqual([r for r in retrieval.search_primary(self.conn, q, scope="official") if r["scope"] == "homebrew"], [])
        self.assertEqual([r for r in retrieval.lookup_cards(self.conn, q, scope="official") if r["scope"] == "homebrew"], [])
        self.assertEqual([r for r in retrieval.search_site_notes(self.conn, q, scope="official") if r["scope"] == "homebrew"], [])
        self.assertEqual([r for r in retrieval.list_all_cards(self.conn, scope="official") if r["scope"] == "homebrew"], [])
        self.assertEqual(retrieval.get_chunk_context(self.conn, self.ids["card_text:Industry Secrets"], scope="official"), [])

    def test_homebrew_scope_includes_official_and_homebrew(self):
        cards = retrieval.lookup_cards(self.conn, "Industry Secrets Production value", scope="homebrew")
        self.assertTrue(any(r["scope"] == "homebrew" and r["title"] == "Industry Secrets" for r in cards))
        notes = retrieval.search_site_notes(self.conn, "Industry Secrets Production", scope="homebrew")
        self.assertTrue(any(r["kind"] == "homebrew_note" for r in notes))
        all_hb = retrieval.list_all_cards(self.conn, scope="homebrew")
        self.assertEqual([c["name"] for c in all_hb], ["Industry Secrets"])
        both = retrieval.list_all_cards(self.conn, scope="all")
        self.assertTrue(any(c["scope"] == "official" for c in both))
        self.assertTrue(any(c["scope"] == "homebrew" for c in both))

    def test_exact_card_name_boost_and_curly_quote_folding(self):
        trade_hits = retrieval.lookup_cards(self.conn, "How does Trade work with commodities?", scope="official")
        self.assertTrue(trade_hits and trade_hits[0]["title"] == "Trade")

        dok_hits = retrieval.lookup_cards(self.conn, "What happens to Dok 'N Pic's Salvage Yard?", scope="official")
        self.assertTrue(dok_hits and "Dok" in dok_hits[0]["title"])

    def test_active_card_ranks_before_superseded(self):
        hits = retrieval.lookup_cards(self.conn, "X-89 Bacterial Weapon", scope="official")
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(hits[0]["removed"], 0)
        self.assertIn("\u03a9\u03a9", hits[0]["title"])

    def test_site_notes_are_never_proof_and_context_works(self):
        notes = retrieval.search_site_notes(self.conn, "PDS destroyed Establish Control", scope="official")
        self.assertTrue(notes)
        self.assertTrue(all(n["is_proof"] == 0 for n in notes))

        ctx = retrieval.get_chunk_context(self.conn, self.ids["primary_source:PDS"], scope="official", window=1)
        self.assertEqual(len(ctx), 2)


class TestBotHelpers(unittest.TestCase):
    def test_excluded_web_sources(self):
        excluded = [
            ("tirules2.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"),
            ("homebrew.tirules2.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/def"),
            ("lite.tirules2.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/ghi"),
            ("tirules.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/jkl"),
            ("ti4rules.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/mno"),
            ("ti4rules.github.io", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/pqr"),
            ("GitHub", "https://github.com/bradleysigma/tirules"),
            ("GitHub", "https://github.com/yjmrobert/tirules"),
            ("scribd.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/stu"),
            ("anyflip.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/vwx"),
            ("pdfcoffee.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/yz1"),
            ("TI4 Living Rules Reference v2.0", "https://example.com/mirror"),
            ("Entropic Scar - tirules2", "https://example.com/page"),
            ("Rules", "https://tirules2.com/R_combat"),
        ]
        for title, uri in excluded:
            self.assertTrue(bot._is_excluded_web_source(title, uri), f"Expected excluded: {(title, uri)}")

        allowed = [
            ("boardgamegeek.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/1"),
            ("reddit.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/2"),
            ("twilight-imperium.fandom.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/3"),
            ("rulespal.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/4"),
            ("fantasyflightgames.com", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/5"),
            ("cdn.svc.asmodee.net", "https://vertexaisearch.cloud.google.com/grounding-api-redirect/6"),
            ("Living Rules Reference v2.0", "https://images-cdn.fantasyflightgames.com/lrr.pdf"),
        ]
        for title, uri in allowed:
            self.assertFalse(bot._is_excluded_web_source(title, uri), f"Expected allowed: {(title, uri)}")

    def test_sanitize_web_queries(self):
        out = bot._sanitize_web_queries([
            "TI4 entropic scar deploy ruling",
            "TI4 graviton -site:tirules2.com -inurl:tirules",
            "   ",
        ])
        self.assertEqual(
            out,
            [
                "TI4 entropic scar deploy ruling -site:tirules2.com -site:tirules.com -site:ti4rules.com -site:scribd.com -inurl:tirules",
                "TI4 graviton -site:tirules2.com -inurl:tirules -site:tirules.com -site:ti4rules.com -site:scribd.com",
            ],
        )

    def test_parse_json_lenient(self):
        self.assertEqual(bot._parse_json_lenient('{"confidence": "high"}'), {"confidence": "high"})
        self.assertEqual(bot._parse_json_lenient('```json\n{"confidence": "low"}\n```'), {"confidence": "low"})
        self.assertEqual(bot._parse_json_lenient('Note:\n{"confidence": "medium"}\nDone'), {"confidence": "medium"})
        self.assertIsNone(bot._parse_json_lenient("not json at all"))

    def test_estimate_cost(self):
        cost = bot.estimate_cost({
            "input_tokens": 1_000_000,
            "cached_tokens": 200_000,
            "output_tokens": 100_000,
            "thoughts_tokens": 50_000,
            "web_search_queries": 2,
        })
        # uncached: 0.8M * $1.50 = $1.20; cached: 0.2M * $0.075 = $0.015; output+thoughts: 0.15M * $7.50 = $1.125
        self.assertAlmostEqual(cost["token_cost_usd"], 2.34, places=6)
        self.assertAlmostEqual(cost["search_cost_post_free_usd"], 0.028, places=6)
        self.assertAlmostEqual(cost["total_cost_post_free_usd"], 2.368, places=6)


class TestTurnstileVerification(unittest.TestCase):
    @staticmethod
    def _fake_urlopen(payload: dict):
        cm = mock.MagicMock()
        cm.__enter__.return_value = io.BytesIO(json.dumps(payload).encode("utf-8"))
        cm.__exit__.return_value = False
        return cm

    def test_missing_and_oversized_tokens(self):
        with mock.patch.object(lambda_server, "TURNSTILE_REQUIRED", True):
            ok, _ = lambda_server.verify_turnstile_token("", "1.2.3.4")
            self.assertFalse(ok)
            ok, _ = lambda_server.verify_turnstile_token("a" * 2049, "1.2.3.4")
            self.assertFalse(ok)

    def test_missing_secret_fails_closed(self):
        with mock.patch.object(lambda_server, "TURNSTILE_REQUIRED", True), \
             mock.patch.object(lambda_server, "get_turnstile_secret", return_value=""):
            ok, _ = lambda_server.verify_turnstile_token("tok", "1.2.3.4")
            self.assertFalse(ok)

    def test_siteverify_failure_and_bad_hostname(self):
        with mock.patch.object(lambda_server, "TURNSTILE_REQUIRED", True), \
             mock.patch.object(lambda_server, "get_turnstile_secret", return_value="sec"), \
             mock.patch.object(
                 lambda_server, "TURNSTILE_ALLOWED_HOSTNAMES",
                 {"tirules2.com", "www.tirules2.com", "homebrew.tirules2.com"},
             ):
            with mock.patch.object(
                lambda_server.urllib.request, "urlopen",
                return_value=self._fake_urlopen({"success": False, "error-codes": ["invalid-input-response"]}),
            ):
                ok, _ = lambda_server.verify_turnstile_token("bad", "1.2.3.4")
                self.assertFalse(ok)

            with mock.patch.object(
                lambda_server.urllib.request, "urlopen",
                return_value=self._fake_urlopen({"success": True, "hostname": "evil.example"}),
            ):
                ok, _ = lambda_server.verify_turnstile_token("tok", "1.2.3.4")
                self.assertFalse(ok)

    def test_allowed_hostnames_and_network_error(self):
        with mock.patch.object(lambda_server, "TURNSTILE_REQUIRED", True), \
             mock.patch.object(lambda_server, "get_turnstile_secret", return_value="sec"), \
             mock.patch.object(
                 lambda_server, "TURNSTILE_ALLOWED_HOSTNAMES",
                 {"tirules2.com", "www.tirules2.com", "homebrew.tirules2.com"},
             ):
            for host in ("tirules2.com", "www.tirules2.com", "homebrew.tirules2.com"):
                with mock.patch.object(
                    lambda_server.urllib.request, "urlopen",
                    return_value=self._fake_urlopen({"success": True, "hostname": host}),
                ):
                    ok, msg = lambda_server.verify_turnstile_token("good", "1.2.3.4")
                    self.assertTrue(ok, f"Expected allowed for {host}: {msg}")

            with mock.patch.object(
                lambda_server.urllib.request, "urlopen",
                side_effect=TimeoutError("timeout"),
            ):
                ok, _ = lambda_server.verify_turnstile_token("tok", "1.2.3.4")
                self.assertFalse(ok)

    def test_disabled_turnstile_allows_empty_token(self):
        with mock.patch.object(lambda_server, "TURNSTILE_REQUIRED", False):
            ok, msg = lambda_server.verify_turnstile_token("", "1.2.3.4")
            self.assertTrue(ok)
            self.assertEqual(msg, "")


class TestSitePageParsing(unittest.TestCase):
    def test_parse_official_and_homebrew_pages(self):
        off_path = os.path.join(REPO_ROOT, "R_combat.php")
        off_items = build_corpus.parse_tirules_page(off_path, is_homebrew=False)
        self.assertGreater(len(off_items), 0)
        self.assertTrue(all(it["url"].startswith("https://tirules2.com/R_combat") for it in off_items))
        self.assertTrue(any("#:~:text=" in it["url"] for it in off_items))

        hb_path = os.path.join(REPO_ROOT, "homebrew", "F_nokar.php")
        hb_items = build_corpus.parse_tirules_page(hb_path, is_homebrew=True)
        self.assertGreater(len(hb_items), 0)
        self.assertTrue(all(it["url"].startswith("https://homebrew.tirules2.com/F_nokar") for it in hb_items))
        self.assertTrue(any("#:~:text=" in it["url"] for it in hb_items))


class TestFeedbackLogging(unittest.TestCase):
    def test_invalid_log_id_and_rating(self):
        for bad_id in ("", "budget#2026-12", "ip#abcdef", "log#bad", "log#2026-12-22T00:00:00Z#ZZZZZZ"):
            ok, status, _ = lambda_server.record_feedback(bad_id, "up")
            self.assertFalse(ok)
            self.assertEqual(status, 400)
        valid_id = "log#2026-12-22T23:00:00Z#0123456789abcdef"
        for bad_rating in ("", "maybe", "1"):
            ok, status, _ = lambda_server.record_feedback(valid_id, bad_rating)
            self.assertFalse(ok)
            self.assertEqual(status, 400)

    def test_valid_feedback_updates_existing_log(self):
        valid_id = "log#2026-12-22T23:00:00Z#0123456789abcdef"
        fake_ddb = mock.MagicMock()
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb):
            for rating in ("up", "down"):
                ok, status, err = lambda_server.record_feedback(valid_id, rating)
                self.assertTrue(ok)
                self.assertEqual(status, 200)
                self.assertEqual(err, "")
                call_kw = fake_ddb.update_item.call_args.kwargs
                self.assertEqual(call_kw["Key"], {"pk": {"S": valid_id}})
                self.assertEqual(call_kw["ConditionExpression"], "attribute_exists(pk)")
                self.assertEqual(call_kw["ExpressionAttributeValues"][":fb"], {"S": rating})

    def test_missing_log_returns_404(self):
        class FakeClientError(Exception):
            def __init__(self):
                super().__init__("conditional check failed")
                self.response = {"Error": {"Code": "ConditionalCheckFailedException"}}

        fake_ddb = mock.MagicMock()
        fake_ddb.update_item.side_effect = FakeClientError()
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb), \
             mock.patch.object(lambda_server, "ClientError", FakeClientError):
            ok, status, _ = lambda_server.record_feedback("log#2026-12-22T23:00:00Z#0123456789abcdef", "down")
            self.assertFalse(ok)
            self.assertEqual(status, 404)

    def test_view_logs_parses_feedback_and_legacy_rows(self):
        with_fb = view_logs._parse_item({
            "ts": {"S": "2026-12-22T23:00:00Z"},
            "cost_usd": {"N": "0.0123"},
            "cached": {"BOOL": False},
            "scope": {"S": "official"},
            "used_web_search": {"BOOL": True},
            "feedback": {"S": "down"},
            "query": {"S": "Test?"},
        })
        self.assertEqual(with_fb["feedback"], "down")

        legacy = view_logs._parse_item({
            "ts": {"S": "2026-12-21T23:00:00Z"},
            "cost_usd": {"N": "0.01"},
            "query": {"S": "Old?"},
        })
        self.assertEqual(legacy["feedback"], "")
        self.assertEqual(legacy["answer_markdown"], "")
        self.assertEqual(legacy["web_sources"], [])
        self.assertEqual(legacy["tirules_links"], [])

    def test_log_query_stores_compact_answer_without_retrieved(self):
        fake_ddb = mock.MagicMock()
        long_ans = "A" * (lambda_server.MAX_LOG_ANSWER_CHARS + 500)
        res = {
            "answer_markdown": long_ans,
            "confidence": "medium",
            "uncertainty_reason": "Edge case unresolved",
            "web_sources": [{"title": "BGG", "url": "https://boardgamegeek.com/thread/1"}],
            "tirules_links": [{"title": "Coexistence", "url": "https://tirules2.com/R_coexistence", "citations": "7"}],
            "retrieved": {"primary": [{"content": "huge blob"}], "cards": []},
        }
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb):
            lid = lambda_server.log_query(
                "Test question?",
                0.025,
                scope="official",
                cached=False,
                used_web_search=True,
                result=res,
            )
        self.assertRegex(lid, lambda_server._LOG_ID_RE)
        item = fake_ddb.put_item.call_args.kwargs["Item"]
        self.assertEqual(len(item["answer_markdown"]["S"]), lambda_server.MAX_LOG_ANSWER_CHARS)
        self.assertEqual(item["confidence"]["S"], "medium")
        self.assertEqual(item["uncertainty_reason"]["S"], "Edge case unresolved")
        self.assertNotIn("retrieved", item)
        parsed = view_logs._parse_item(item)
        self.assertEqual(parsed["confidence"], "medium")
        self.assertEqual(parsed["web_sources"], [{"title": "BGG", "url": "https://boardgamegeek.com/thread/1"}])
        self.assertEqual(parsed["tirules_links"][0]["title"], "Coexistence")


@unittest.skipUnless(os.path.exists(retrieval.DEFAULT_DB), "local corpus.sqlite not present")
class TestOptionalLocalCorpusBenchmark(unittest.TestCase):
    def test_official_vs_homebrew_isolation_on_local_corpus(self):
        q = "How does Industry Secrets (Shipwrights of Axis promissory note) interact with a unit's Production value?"
        off = bot.ask(q, scope="official", dry_run=True)
        hb_in_off = sum(1 for r in off["retrieved"]["cards"] if r["scope"] == "homebrew") + sum(
            1 for r in off["retrieved"]["notes"] if r["kind"] == "homebrew_note"
        )
        self.assertEqual(hb_in_off, 0)

        hb = bot.ask(q, scope="homebrew", dry_run=True)
        hb_in_hb = sum(1 for r in hb["retrieved"]["cards"] if r["scope"] == "homebrew") + sum(
            1 for r in hb["retrieved"]["notes"] if r["kind"] == "homebrew_note"
        )
        self.assertGreater(hb_in_hb, 0)


if __name__ == "__main__":
    unittest.main()

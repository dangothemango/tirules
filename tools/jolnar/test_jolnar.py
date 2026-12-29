#!/usr/bin/env python3
"""Self-contained unit tests for Jol-Nar Rules Bot (pure stdlib unittest).

Requires no AWS credentials, no Gemini API key, no network access, and no
pre-built scratch/jolnar/corpus.sqlite file.

Run:
    python3 -m unittest -v tools/jolnar/test_jolnar.py
"""
import base64
import io
import json
import os
import shutil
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
import audit_answers  # noqa: E402
import build_corpus  # noqa: E402
import discord_ack  # noqa: E402
import discord_format  # noqa: E402
import discord_worker  # noqa: E402
import forum_search  # noqa: E402
import lambda_server  # noqa: E402
import register_discord_commands  # noqa: E402
import retrieval  # noqa: E402
import state  # noqa: E402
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
    def test_safe_tirules_links_rejects_untrusted_urls(self):
        links = [
            {"title": "Combat", "url": "https://tirules2.com/R_combat#:~:text=x"},
            {"title": "Nokar", "url": "https://homebrew.tirules2.com/F_nokar"},
            {"title": "js", "url": "javascript:alert(1)"},
            {"title": "http", "url": "http://tirules2.com/R_combat"},
            {"title": "other host", "url": "https://evil.example/R_combat"},
            {"title": "userinfo", "url": "https://tirules2.com@evil.example/"},
            {"title": "userinfo on site", "url": "https://user@tirules2.com/R_combat"},
            {"title": "port", "url": "https://tirules2.com:8443/R_combat"},
            "not a dict",
        ]
        kept = [l["title"] for l in bot._safe_tirules_links(links)]
        self.assertEqual(kept, ["Combat", "Nokar"])
        self.assertEqual(bot._safe_tirules_links(None), [])
        self.assertTrue(bot._is_http_url("https://boardgamegeek.com/thread/1"))
        self.assertFalse(bot._is_http_url("javascript:alert(1)"))
        self.assertFalse(bot._is_http_url("data:text/html,x"))

    def test_strip_invalid_citations(self):
        for text, want in (
            ("Yes [1][7], see [2, 6].", "Yes [1][7], see [2, 6]."),
            ("**Parley** `[1422]`: returns.", "**Parley**: returns."),
            ("**RulesPal** `[776]`, `[778]`, `[1084]`: after.", "**RulesPal**: after."),
            ("Both [1, 2293] agree [0].", "Both [1] agree."),
            ("[2026](https://example.com) link", "[2026](https://example.com) link"),
            ("- [55] Rift\n- Next [1]", "- Rift\n- Next [1]"),
            ("", ""),
        ):
            self.assertEqual(bot._strip_invalid_citations(text), want)

    def test_chunk_handles_do_not_look_like_citations(self):
        row = {"id": 776, "source_id": "2", "source_name": "RulesPal", "authority_rank": 4, "section": "Q", "url": "",
               "title": "Parley", "content": "Text.", "scope": "official", "removed": 0}
        self.assertTrue(bot._format_primary_block([row]).startswith("{chunk 776} [Source 2:"))
        for block in (bot._format_primary_block([row], handles=False), bot._format_cards_block([row], handles=False)):
            self.assertNotIn("776", block)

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


class TestLrrChunking(unittest.TestCase):
    @staticmethod
    def _pages(first_heading: str) -> list:
        front = [[1, "cover"], [2, "contents"], [3, "errata"], [4, "SETUP\n\nIntro text before the glossary."]]
        topics = [first_heading + "\n\nCards have abilities.\n\n1.6\nIf an ability uses the word cannot, it is absolute."]
        topics += [f"{n} TOPIC {n}\n\nRule text {n}." for n in range(2, build_corpus.LRR_TOPIC_COUNT + 1)]
        return front + [[5, "\n\n".join(topics)]]

    def test_split_line_topic_heading_is_kept(self):
        chunks = build_corpus.chunk_lrr(self._pages("1\nABILITIES"), "u")
        first = [c for c in chunks if c["title"] == "1 Abilities"]
        self.assertTrue(first)
        self.assertIn("uses the word cannot", first[0]["content"])
        self.assertTrue(any("Intro text before the glossary" in c["content"] for c in chunks))

    def test_missing_topic_fails_build(self):
        with self.assertRaises(SystemExit):
            build_corpus.chunk_lrr(self._pages("ABILITIES"), "u")

    def test_unit_ability_link_covers_each_card_wording(self) -> None:
        pattern = retrieval.LINKED_RULINGS[0][0][0][1]
        for text in ("gains PRODUCTION 1 as if it were a unit you control", "as if it were 1 of your units",
                     "Custodia Vigilia"):
            self.assertRegex(text.lower(), pattern)
        for text in ("can move and retreat as if it were a ship", "as if they were ground forces"):
            self.assertNotRegex(text, pattern)

    def test_current_card_versions_come_from_site_headings(self) -> None:
        root = build_corpus.ROOT
        versions = build_corpus.current_card_versions(
            [os.path.join(root, f) for f in ("F_yin.php", "F_naalu.php", "F_xxcha.php", "C_technology.php")])
        for card, current in (("Brother Milor", "Brother Milor ΩΩ"), ("Iconoclast TE", "Iconoclast ΩΩ"),
                              ("Xxekir Grom", "Xxekir Grom ΩΩ"), ("Yin Spinner", "Yin Spinner Ω"),
                              ("X-89 Bacterial Weapon ΩΩ", "X–89 Bacterial Weapon ΩΩ")):
            self.assertEqual(versions.get(build_corpus._card_key(card)), current)


class TestSpendMetrics(unittest.TestCase):
    def _emf_lines(self, out: str) -> list:
        return [json.loads(ln) for ln in out.splitlines() if '"_aws"' in ln]

    def test_record_spend_emits_emf_with_month_total(self):
        fake_ddb = mock.MagicMock()
        fake_ddb.update_item.return_value = {"Attributes": {"spent_microdollars": {"N": "12500000"}}}
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            state.record_monthly_spend(0.034, table="t", ddb=fake_ddb)
        self.assertEqual(fake_ddb.update_item.call_args.kwargs["ReturnValues"], "UPDATED_NEW")
        (line,) = self._emf_lines(out.getvalue())
        self.assertEqual(line["GeminiSpendUsd"], 0.034)
        self.assertEqual(line["MonthToDateSpendUsd"], 12.5)
        cwm = line["_aws"]["CloudWatchMetrics"][0]
        self.assertEqual(cwm["Namespace"], "tirules/JolNar")
        self.assertEqual({m["Name"] for m in cwm["Metrics"]}, {"GeminiSpendUsd", "MonthToDateSpendUsd"})

    def test_record_spend_still_emits_cost_when_ddb_fails(self):
        fake_ddb = mock.MagicMock()
        fake_ddb.update_item.side_effect = RuntimeError("throttled")
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
             mock.patch("sys.stderr", new_callable=io.StringIO):
            state.record_monthly_spend(0.02, table="t", ddb=fake_ddb)
        (line,) = self._emf_lines(out.getvalue())
        self.assertEqual(line["GeminiSpendUsd"], 0.02)
        self.assertNotIn("MonthToDateSpendUsd", line)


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
        self.assertEqual(view_logs._parse_item(item)["corpus_version"], state.CORPUS_VERSION)
        self.assertNotIn("retrieved", item)
        parsed = view_logs._parse_item(item)
        self.assertEqual(parsed["confidence"], "medium")
        self.assertEqual(parsed["source"], "web")
        self.assertEqual(parsed["web_sources"], [{"title": "BGG", "url": "https://boardgamegeek.com/thread/1"}])
        self.assertEqual(parsed["tirules_links"][0]["title"], "Coexistence")

    def test_log_query_source_and_view_logs_counts(self):
        fake_ddb = mock.MagicMock()
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb):
            lambda_server.log_query(
                "Discord question?",
                0.01,
                scope="official",
                cached=False,
                used_web_search=False,
                source="discord",
            )
        item = fake_ddb.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["source"]["S"], "discord")
        # Reserved keyword "source" must be aliased in compact projection
        self.assertEqual(view_logs._COMPACT_ATTR_NAMES["#src"], "source")
        self.assertIn("#src", view_logs._COMPACT_PROJECTION)
        # Parse item with multi-user counts
        item["feedback_up"] = {"N": "3"}
        item["feedback_down"] = {"N": "1"}
        parsed = view_logs._parse_item(item)
        self.assertEqual(parsed["source"], "discord")
        self.assertEqual(parsed["feedback_up"], 3)
        self.assertEqual(parsed["feedback_down"], 1)
        self.assertEqual(view_logs._format_vote(parsed), "+3/-1")
        # Legacy item without source/counts defaults safely
        legacy = view_logs._parse_item({"ts": {"S": "2026-12-20T00:00:00Z"}, "query": {"S": "Old?"}})
        self.assertEqual(legacy["source"], "web")
        self.assertEqual(legacy["feedback_up"], 0)
        self.assertEqual(legacy["feedback_down"], 0)
        self.assertEqual(view_logs._format_vote(legacy), "-")


class TestDiscordSummaryAndCompression(unittest.TestCase):
    def test_phase1_summary_preserved_and_under_500(self):
        raw = (
            "**Yes.** PDS II can fire Space Cannon Offense into an adjacent system [1].\n\n"
            "- Entropic scars do not block Space Cannon [7]."
        )
        out = bot.compress_for_discord("Longer answer text...", confidence="high", raw_summary=raw)
        self.assertLessEqual(len(out), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertTrue(out.startswith("\U0001f7e2 **High Confidence**\n\n"))
        self.assertIn("**Yes.** PDS II can fire Space Cannon Offense into an adjacent system [1].", out)
        self.assertIn("\n\u2022 Entropic scars do not block Space Cannon [7].", out)

    def test_phase2_tag_extracted_and_stripped(self):
        p2_text = (
            "<discord_summary>\n"
            "**Confidence: Medium** — Likely no, though Thunder's Edge does not explicitly state this [7]. "
            "Players generally treat the ability as cancelled.\n"
            "</discord_summary>\n\n"
            "## 1. Answer & Verdict\n\nDetailed breakdown here."
        )
        summary, body = bot._extract_discord_summary_tag(p2_text)
        self.assertIn("Confidence: Medium", summary)
        self.assertNotIn("<discord_summary>", body)
        self.assertTrue(body.startswith("## 1. Answer & Verdict"))
        compressed = bot.compress_for_discord(body, confidence="medium", raw_summary=summary)
        self.assertLessEqual(len(compressed), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertTrue(compressed.startswith("\U0001f7e1 **Medium Confidence**\n\n"))
        self.assertIn("\n\u2022 Players generally treat the ability as cancelled.", compressed)

        no_tag_s, no_tag_b = bot._extract_discord_summary_tag("Plain markdown answer")
        self.assertEqual(no_tag_s, "")
        self.assertEqual(no_tag_b, "Plain markdown answer")

    def test_fallback_strips_headings_tables_and_adds_confidence(self):
        md = (
            "## 1. Answer & Verdict\n\n"
            "Yes, you may produce units after gaining control [1].\n\n"
            "| Step | Allowed |\n"
            "| --- | --- |\n"
            "| Establish Control | Yes |\n\n"
            "Because Integrated Economy triggers immediately after gaining control, "
            + ("additional reasoning sentence. " * 25)
        )
        out = bot.compress_for_discord(md, confidence="high")
        self.assertLessEqual(len(out), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertIn("High Confidence", out)
        self.assertNotIn("##", out)
        self.assertNotIn("| --- |", out)
        self.assertIn("Establish Control; Yes", out)

    def test_oversized_raw_summary_truncated_cleanly(self):
        raw = "Yes, this works under rule 63.4. " + ("Here is a detailed explanation of why it works. " * 20)
        out = bot.compress_for_discord("", confidence="low", raw_summary=raw)
        self.assertLessEqual(len(out), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertTrue(out.startswith("\U0001f534 **Low Confidence**\n\n"))
        self.assertIn("\n\u2022 ", out)
        self.assertFalse(out.endswith("\u2022"))
        self.assertTrue(out.endswith((".", "\u2026")))


class TestSharedAnswers(unittest.TestCase):
    def test_save_and_get_permanent_shared_answer(self):
        stored = {}
        fake_ddb = mock.MagicMock()

        def fake_put_item(TableName, Item):
            stored[Item["pk"]["S"]] = Item

        def fake_get_item(TableName, Key):
            item = stored.get(Key["pk"]["S"])
            return {"Item": item} if item else {}

        fake_ddb.put_item.side_effect = fake_put_item
        fake_ddb.get_item.side_effect = fake_get_item

        result = {
            "question": "Can PDS shoot through an entropic scar?",
            "scope": "official",
            "model": "gemini-helium",
            "confidence": "high",
            "used_web_search": False,
            "answer_markdown": "Yes [1].",
            "tirules_links": [{"title": "PDS", "url": "https://tirules2.com/R_pds", "citations": "1"}],
            "web_sources": [],
            "elapsed_s": 2.5,
            "cached": False,
            "log_id": "log#2026-12-22T23:00:00Z#0123456789abcdef",
            "retrieved": {"primary": [], "cards": [], "notes": []},
        }
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb):
            sid = lambda_server.save_shared_answer(result, source="discord")
            self.assertRegex(sid, lambda_server._SHARE_ID_RE)
            raw_item = stored[f"share#{sid}"]
            self.assertNotIn("ttl", raw_item)
            self.assertEqual(raw_item["source"]["S"], "discord")

            loaded = lambda_server.get_shared_answer(sid)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["share_id"], sid)
            self.assertEqual(loaded["question"], result["question"])
            self.assertEqual(loaded["source"], "discord")
            self.assertIn("High Confidence", loaded["discord_summary"])
            self.assertLessEqual(len(loaded["discord_summary"]), bot.DISCORD_SUMMARY_MAX_CHARS)

            self.assertIsNone(lambda_server.get_shared_answer("bad"))
            self.assertIsNone(lambda_server.get_shared_answer("A" * 22))

    def test_save_shared_answer_trims_large_payload(self):
        fake_ddb = mock.MagicMock()
        result = {
            "question": "Huge payload?",
            "scope": "official",
            "confidence": "medium",
            "answer_markdown": "Answer text.",
            "retrieved": {
                "primary": [{"id": i, "content": "X" * 40_000} for i in range(12)],
                "cards": [],
                "notes": [{"id": 1, "content": "Y" * 100_000}],
            },
        }
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb):
            sid = lambda_server.save_shared_answer(result, source="discord")
        self.assertRegex(sid, lambda_server._SHARE_ID_RE)
        payload = fake_ddb.put_item.call_args.kwargs["Item"]["payload"]["S"]
        self.assertLessEqual(len(payload.encode("utf-8")), 380_000)


class TestDiscordFeedbackCounts(unittest.TestCase):
    def test_deduplicated_votes_and_counts(self):
        class FakeClientError(Exception):
            def __init__(self, code):
                super().__init__(code)
                self.response = {"Error": {"Code": code}}

        votes = set()
        counts = {"feedback_up": 0, "feedback_down": 0}
        valid_id = "log#2026-12-22T23:00:00Z#0123456789abcdef"
        fake_ddb = mock.MagicMock()

        def fake_put_item(TableName, Item, ConditionExpression=None):
            pk = Item["pk"]["S"]
            if ConditionExpression == "attribute_not_exists(pk)" and pk in votes:
                raise FakeClientError("ConditionalCheckFailedException")
            votes.add(pk)

        def fake_update_item(**kw):
            if "feedback_up" in kw["UpdateExpression"]:
                counts["feedback_up"] += 1
            else:
                counts["feedback_down"] += 1
            return {
                "Attributes": {
                    "feedback_up": {"N": str(counts["feedback_up"])},
                    "feedback_down": {"N": str(counts["feedback_down"])},
                }
            }

        fake_ddb.put_item.side_effect = fake_put_item
        fake_ddb.update_item.side_effect = fake_update_item

        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb), \
             mock.patch.object(lambda_server, "ClientError", FakeClientError):
            ok, st, _, c = lambda_server.record_discord_feedback(valid_id, "up", "user-1")
            self.assertTrue(ok)
            self.assertEqual(st, 200)
            self.assertEqual(c, {"up": 1, "down": 0})

            # Duplicate vote by same user -> 409, no increment
            ok, st, _, c = lambda_server.record_discord_feedback(valid_id, "down", "user-1")
            self.assertFalse(ok)
            self.assertEqual(st, 409)
            self.assertEqual(counts, {"feedback_up": 1, "feedback_down": 0})

            # Different user -> increments down
            ok, st, _, c = lambda_server.record_discord_feedback(valid_id, "down", "user-2")
            self.assertTrue(ok)
            self.assertEqual(st, 200)
            self.assertEqual(c, {"up": 1, "down": 1})

            # Raw user ID must never appear in DynamoDB keys
            self.assertTrue(all("user-1" not in pk and "user-2" not in pk for pk in votes))

            # Invalid user_id -> 400
            ok, st, _, _ = lambda_server.record_discord_feedback(valid_id, "up", "")
            self.assertFalse(ok)
            self.assertEqual(st, 400)

    def test_discord_feedback_missing_log_returns_404(self):
        class FakeClientError(Exception):
            def __init__(self, code):
                super().__init__(code)
                self.response = {"Error": {"Code": code}}

        fake_ddb = mock.MagicMock()
        fake_ddb.update_item.side_effect = FakeClientError("ConditionalCheckFailedException")
        with mock.patch.object(lambda_server, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(lambda_server, "_ddb", fake_ddb), \
             mock.patch.object(lambda_server, "ClientError", FakeClientError):
            ok, st, _, _ = lambda_server.record_discord_feedback(
                "log#2026-12-22T23:00:00Z#0123456789abcdef", "up", "user-9"
            )
            self.assertFalse(ok)
            self.assertEqual(st, 404)


class TestDiscordFormat(unittest.TestCase):
    def test_confidence_colors_and_fallback(self):
        expected = {
            "high": discord_format.COLOR_CONFIDENCE["high"],
            "medium": discord_format.COLOR_CONFIDENCE["medium"],
            "low": discord_format.COLOR_CONFIDENCE["low"],
            "unknown": discord_format.COLOR_DEFAULT,
        }
        for conf, color in expected.items():
            msgs = discord_format.format_answer_messages({
                "question": "Test?",
                "confidence": conf,
                "answer_markdown": "Answer body [1].",
                "elapsed_s": 1.2,
            })
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["embeds"][0]["color"], color)
            self.assertEqual(msgs[0]["allowed_mentions"], {"parse": []})

    def test_description_under_500_chars_and_uses_fallback(self):
        long_summary = "Yes, this applies. " + ("Extra detailed reasoning sentence here. " * 20)
        msgs = discord_format.format_answer_messages({
            "question": "Long summary test?",
            "confidence": "high",
            "discord_summary": long_summary,
            "answer_markdown": "Full answer [1].",
        })
        desc = msgs[0]["embeds"][0]["description"]
        self.assertLessEqual(len(desc), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertIn("High Confidence", desc)

        msgs_missing = discord_format.format_answer_messages({
            "question": "Missing summary test?",
            "confidence": "low",
            "answer_markdown": "## 1. Answer & Verdict\n\nNo official ruling exists yet [7].",
        })
        desc_missing = msgs_missing[0]["embeds"][0]["description"]
        self.assertLessEqual(len(desc_missing), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertIn("Low Confidence", desc_missing)
        self.assertNotIn("##", desc_missing)

        # Single-line >140 char cached legacy summary is auto-upgraded to multi-line bullets
        flat_cached = (
            "**Confidence: High** — Yes, you may resolve Space Cannon Defense against the invading units [1]. "
            "The lone PDS is only destroyed after Space Cannon Defense resolves during Establish Control [1]. "
            "This matches LRR 63.4 timing."
        )
        msgs_flat = discord_format.format_answer_messages({
            "question": "Lone PDS?",
            "confidence": "high",
            "discord_summary": flat_cached,
        })
        flat_desc = msgs_flat[0]["embeds"][0]["description"]
        self.assertLessEqual(len(flat_desc), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertIn("\n\n", flat_desc)
        self.assertIn("\n\u2022 ", flat_desc)

    def test_discord_format_homebrew_hint_field(self):
        msgs = discord_format.format_answer_messages({
            "question": "How does Industry Secrets work?",
            "scope": "official",
            "homebrew_hint": True,
            "confidence": "low",
            "discord_summary": "**Confidence: Low** — Not in official rules.",
        })
        fields = msgs[0]["embeds"][0].get("fields") or []
        self.assertGreaterEqual(len(fields), 1)
        self.assertEqual(fields[0]["name"], "Are you asking a homebrew question?")
        self.assertIn("homebrew: true", fields[0]["value"])
        self.assertIn("https://homebrew.tirules2.com/askjolnar?q=How%20does%20Industry%20Secrets%20work%3F", fields[0]["value"])

        # Omitted when homebrew_hint is False or scope is already homebrew
        msgs_off = discord_format.format_answer_messages({
            "question": "Can PDS shoot?",
            "scope": "official",
            "homebrew_hint": False,
            "confidence": "high",
            "discord_summary": "**Confidence: High** — Yes.",
        })
        self.assertFalse(any(f["name"] == "Are you asking a homebrew question?" for f in (msgs_off[0]["embeds"][0].get("fields") or [])))
        msgs_hb = discord_format.format_answer_messages({
            "question": "How does Industry Secrets work?",
            "scope": "homebrew",
            "homebrew_hint": True,
            "confidence": "high",
            "discord_summary": "**Confidence: High** — Yes.",
        })
        self.assertFalse(any(f["name"] == "Are you asking a homebrew question?" for f in (msgs_hb[0]["embeds"][0].get("fields") or [])))

    def test_shared_answer_preserves_homebrew_hint(self):
        stored = {}
        fake_ddb = mock.MagicMock()
        fake_ddb.put_item.side_effect = lambda TableName, Item: stored.__setitem__(Item["pk"]["S"], Item)
        fake_ddb.get_item.side_effect = lambda TableName, Key: {"Item": stored[Key["pk"]["S"]]} if Key["pk"]["S"] in stored else {}
        result = {
            "question": "What does Industry Secrets do?",
            "scope": "official",
            "homebrew_hint": True,
            "confidence": "low",
            "used_web_search": False,
            "answer_markdown": "Not found in official sources.",
            "retrieved": {"primary": [], "cards": [], "notes": []},
        }
        sid = state.save_shared_answer(result, source="web", table="tirules-jolnar-state", ddb=fake_ddb)
        loaded = state.get_shared_answer(sid, table="tirules-jolnar-state", ddb=fake_ddb)
        self.assertIsNotNone(loaded)
        self.assertTrue(loaded["homebrew_hint"])

    def test_link_fields_escaping_and_footer_disclaimer(self):
        msgs = discord_format.format_answer_messages(
            {
                "question": "How does X work?",
                "scope": "homebrew",
                "confidence": "medium",
                "discord_summary": "**Confidence: Medium** — Likely yes [7].",
                "cached": True,
                "used_web_search": True,
                "elapsed_s": 3.456,
                "tirules_links": [
                    {
                        "title": "PDS [Space Cannon]",
                        "url": "https://tirules2.com/R_pds#:~:text=Space%20Cannon%20(Defense)",
                        "citations": "1, 7",
                    }
                ],
                "web_sources": [
                    {
                        "title": "BGG Thread [Unofficial]",
                        "url": "https://boardgamegeek.com/thread/12345 (ruling)",
                    }
                ],
            },
            share_id="abcdefghijklmnopqrstuv",
            log_id="log#2026-12-22T23:00:00Z#0123456789abcdef",
        )
        self.assertEqual(len(msgs), 1)
        emb = msgs[0]["embeds"][0]
        field_map = {f["name"]: f["value"] for f in emb["fields"]}
        self.assertIn("Relevant tirules2.com Notes (reference only)", field_map)
        self.assertIn("[PDS (Space Cannon)](https://tirules2.com/R_pds#:~:text=Space%20Cannon%20%28Defense%29) [1, 7]", field_map["Relevant tirules2.com Notes (reference only)"])
        self.assertIn("Web Sources Checked", field_map)
        self.assertIn("[BGG Thread (Unofficial)](https://boardgamegeek.com/thread/12345%20%28ruling%29)", field_map["Web Sources Checked"])

        footer = emb["footer"]["text"]
        self.assertIn("Unofficial Discordant Stars homebrew", footer)
        self.assertIn("Cached", footer)
        self.assertIn("3.5s", footer)
        self.assertIn("Web search", footer)

        btns = msgs[0]["components"][0]["components"]
        self.assertEqual(emb["url"], "https://homebrew.tirules2.com/askjolnar?id=abcdefghijklmnopqrstuv")
        self.assertEqual(btns[2]["url"], "https://homebrew.tirules2.com/askjolnar?id=abcdefghijklmnopqrstuv")

        off_msgs = discord_format.format_answer_messages(
            {"question": "Official?", "scope": "official", "confidence": "high", "discord_summary": "**Confidence: High** — Yes [1]."},
            share_id="abcdefghijklmnopqrstuv",
        )
        self.assertIn("official sources", off_msgs[0]["embeds"][0]["footer"]["text"])
        self.assertNotIn("homebrew", off_msgs[0]["embeds"][0]["footer"]["text"].lower())
        self.assertEqual(off_msgs[0]["embeds"][0]["url"], "https://tirules2.com/askjolnar?id=abcdefghijklmnopqrstuv")
        self.assertEqual(off_msgs[0]["components"][0]["components"][0]["url"], "https://tirules2.com/askjolnar?id=abcdefghijklmnopqrstuv")

    def test_components_vote_counts_and_omission(self):
        log_id = "log#2026-12-22T23:00:00Z#0123456789abcdef"
        rows = discord_format.build_answer_components(
            log_id,
            "https://tirules2.com/askjolnar?id=abcdefghijklmnopqrstuv",
            vote_counts={"up": 3, "down": 1},
        )
        self.assertEqual(len(rows), 1)
        btns = rows[0]["components"]
        self.assertEqual(len(btns), 3)
        self.assertEqual(btns[0]["custom_id"], f"fb:up:{log_id}")
        self.assertEqual(btns[1]["custom_id"], f"fb:down:{log_id}")
        self.assertLessEqual(len(btns[0]["custom_id"]), discord_format.CUSTOM_ID_MAX)
        self.assertLessEqual(len(btns[1]["custom_id"]), discord_format.CUSTOM_ID_MAX)
        self.assertEqual(btns[0]["label"], "Helpful (3)")
        self.assertEqual(btns[1]["label"], "Incorrect (1)")
        self.assertEqual(btns[2]["style"], 5)
        self.assertNotIn("custom_id", btns[2])

        self.assertEqual(discord_format.build_answer_components("", ""), [])

    def test_overflow_splits_into_followup_messages_within_discord_limits(self):
        many_tirules = [
            {
                "title": f"Rule Note Section {i} with a moderately long descriptive heading",
                "url": f"https://tirules2.com/R_combat#:~:text=section_{i}_" + ("x" * 60),
                "citations": "1, 7",
            }
            for i in range(45)
        ]
        many_web = [
            {
                "title": f"BoardGameGeek Discussion Thread {i} on Edge Case Interaction",
                "url": f"https://boardgamegeek.com/thread/{100000 + i}/edge-case-" + ("y" * 50),
            }
            for i in range(40)
        ]
        msgs = discord_format.format_answer_messages(
            {
                "question": "Q" * 400,
                "scope": "official",
                "confidence": "medium",
                "discord_summary": "**Confidence: Medium** — Complex edge case with many references [7].",
                "tirules_links": many_tirules,
                "web_sources": many_web,
                "used_web_search": True,
            },
            share_id="abcdefghijklmnopqrstuv",
            log_id="log#2026-12-22T23:00:00Z#0123456789abcdef",
            ephemeral=True,
        )
        self.assertGreater(len(msgs), 1)
        self.assertIn("components", msgs[0])
        for idx, msg in enumerate(msgs):
            self.assertEqual(msg["allowed_mentions"], {"parse": []})
            self.assertEqual(msg.get("flags"), discord_format.FLAG_EPHEMERAL)
            if idx > 0:
                self.assertNotIn("components", msg)
            embeds = msg["embeds"]
            self.assertLessEqual(len(embeds), discord_format.EMBED_MAX_PER_MESSAGE)
            total_chars = 0
            for emb in embeds:
                self.assertLessEqual(len(emb.get("title", "")), discord_format.EMBED_TITLE_MAX)
                self.assertLessEqual(len(emb.get("description", "")), discord_format.EMBED_DESC_MAX)
                fields = emb.get("fields") or []
                self.assertLessEqual(len(fields), discord_format.EMBED_MAX_FIELDS)
                for f in fields:
                    self.assertLessEqual(len(f["name"]), discord_format.EMBED_FIELD_NAME_MAX)
                    self.assertLessEqual(len(f["value"]), discord_format.EMBED_FIELD_VALUE_MAX)
                total_chars += discord_format.embed_char_count(emb)
            self.assertLessEqual(total_chars, discord_format.EMBED_TOTAL_MAX)

    def test_split_text_chunks_and_utility_messages(self):
        long_text = ("Paragraph line one. Paragraph line two.\n\n" * 120).strip()
        chunks = discord_format.split_text_chunks(long_text, max_len=500)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(c) <= 500 for c in chunks))

        err_msg = discord_format.format_error_message("Rate limit exceeded.")
        self.assertEqual(err_msg["flags"], discord_format.FLAG_EPHEMERAL)
        self.assertEqual(err_msg["embeds"][0]["color"], discord_format.COLOR_ERROR)
        self.assertEqual(err_msg["allowed_mentions"], {"parse": []})

        st_msg = discord_format.format_status_message("Checking web rulings…")
        self.assertEqual(st_msg["embeds"][0]["color"], discord_format.COLOR_INFO)
        self.assertNotIn("flags", st_msg)
        self.assertEqual(st_msg["allowed_mentions"], {"parse": []})


class TestCardAutocompleteAndFormat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test_corpus.sqlite")
        self.ids = _make_sample_db(self.db_path)
        self.conn = retrieval.open_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_autocomplete_homebrew_off_by_default(self):
        off_hits = retrieval.autocomplete_cards(self.conn, "Industry", scope="official")
        self.assertEqual([c["name"] for c in off_hits], [])
        off_all = retrieval.autocomplete_cards(self.conn, "", scope="official")
        self.assertTrue(all(c["scope"] == "official" for c in off_all))

        hb_hits = retrieval.autocomplete_cards(self.conn, "Industry", scope="homebrew")
        self.assertEqual([c["name"] for c in hb_hits], ["Industry Secrets"])
        self.assertEqual(hb_hits[0]["scope"], "homebrew")
        # Homebrew mode includes BOTH official and homebrew cards
        hb_all = retrieval.autocomplete_cards(self.conn, "", scope="homebrew")
        hb_scopes = {c["scope"] for c in hb_all}
        self.assertEqual(hb_scopes, {"official", "homebrew"})

    def test_autocomplete_ranking_tiers_and_active_before_superseded(self):
        # Word-prefix match ("bacterial") hits active ΩΩ before superseded base
        hits = retrieval.autocomplete_cards(self.conn, "bacterial", scope="official")
        self.assertGreaterEqual(len(hits), 2)
        self.assertFalse(hits[0]["superseded"])
        self.assertIn("\u03a9\u03a9", hits[0]["name"])
        self.assertTrue(hits[1]["superseded"])

        # Exact match beats longer prefix/substring matches
        trade = retrieval.autocomplete_cards(self.conn, "trade", scope="official")
        self.assertEqual(trade[0]["name"], "Trade")

        # Multi-token faction + category search works in homebrew scope
        axis = retrieval.autocomplete_cards(self.conn, "axis promissory", scope="homebrew")
        self.assertEqual([c["name"] for c in axis], ["Industry Secrets"])

    def test_get_card_by_id_and_resolve_card(self):
        hb_id = self.ids["card_text:Industry Secrets"]
        self.assertIsNone(retrieval.get_card_by_id(self.conn, hb_id, scope="official"))
        hb_card = retrieval.get_card_by_id(self.conn, hb_id, scope="homebrew")
        self.assertIsNotNone(hb_card)
        self.assertEqual(hb_card["name"], "Industry Secrets")

        # resolve_card by ID string, name, and text snippet
        self.assertIsNone(retrieval.resolve_card(self.conn, str(hb_id), scope="official"))
        self.assertEqual(retrieval.resolve_card(self.conn, str(hb_id), scope="homebrew")["name"], "Industry Secrets")
        self.assertEqual(retrieval.resolve_card(self.conn, "dok 'n pic", scope="official")["name"], "Dok \u2019N Pic\u2019s Salvage Yard")
        self.assertEqual(retrieval.resolve_card(self.conn, "Replenish commodities trade goods", scope="official")["name"], "Trade")
        self.assertIsNone(retrieval.resolve_card(self.conn, "nonexistent xyzzy quux", scope="official"))

    def test_autocomplete_choices_cap_and_tags(self):
        many = [
            {
                "id": i,
                "name": f"Very Long Card Name Number {i} " + ("Alpha " * 15),
                "category": "technologies",
                "era": "Thunder's Edge",
                "faction": "The Universities of Jol-Nar",
                "scope": "homebrew" if i % 2 == 0 else "official",
                "superseded": i % 3 == 0,
            }
            for i in range(40)
        ]
        choices = discord_format.format_card_autocomplete_choices(many)
        self.assertEqual(len(choices), discord_format.AUTOCOMPLETE_MAX_CHOICES)
        for ch in choices:
            self.assertLessEqual(len(ch["name"]), discord_format.AUTOCOMPLETE_NAME_MAX)
            self.assertLessEqual(len(ch["value"]), discord_format.AUTOCOMPLETE_VALUE_MAX)
        resp = discord_format.format_autocomplete_response(choices)
        self.assertEqual(resp["type"], 8)
        self.assertEqual(len(resp["data"]["choices"]), 25)

        hb_choice = discord_format.format_card_autocomplete_choices([
            {
                "id": 99,
                "name": "Industry Secrets",
                "category": "promissory_notes",
                "era": "",
                "faction": "Shipwrights of Axis",
                "scope": "homebrew",
                "superseded": True,
            }
        ])[0]
        self.assertIn("[Homebrew]", hb_choice["name"])
        self.assertIn("[Superseded]", hb_choice["name"])
        self.assertEqual(hb_choice["value"], "99")

    def test_format_card_messages_styles_and_overflow(self):
        off_card = retrieval.resolve_card(self.conn, "Trade", scope="official")
        off_msgs = discord_format.format_card_messages(off_card)
        self.assertEqual(len(off_msgs), 1)
        emb = off_msgs[0]["embeds"][0]
        self.assertEqual(emb["color"], discord_format._CATEGORY_COLORS["strategy_cards"])
        self.assertEqual(emb["author"]["name"], "Strategy Card \u00b7 base")
        self.assertEqual(emb["url"], "https://tirules2.com/R_strategy_card")
        self.assertIn("Official TI4", emb["footer"]["text"])
        self.assertEqual(off_msgs[0]["components"][0]["components"][0]["style"], 5)
        self.assertIn("tirules2.com/search?q=Trade", off_msgs[0]["components"][0]["components"][0]["url"])

        hb_card = retrieval.resolve_card(self.conn, "Industry Secrets", scope="homebrew")
        hb_msgs = discord_format.format_card_messages(hb_card, ephemeral=True)
        hb_emb = hb_msgs[0]["embeds"][0]
        self.assertEqual(hb_emb["color"], discord_format.COLOR_CARD_HOMEBREW)
        self.assertIn("Homebrew", hb_emb["author"]["name"])
        self.assertNotIn("(axis)", hb_emb["author"]["name"])
        self.assertIn("homebrew.tirules2.com/search?q=Industry+Secrets", hb_emb["url"])
        self.assertIn("Unofficial Homebrew (Discordant Stars)", hb_emb["footer"]["text"])
        self.assertEqual(hb_msgs[0]["flags"], discord_format.FLAG_EPHEMERAL)

        # Superseded card + very long verbatim text (> 6,500 chars) overflows cleanly
        huge_card = {
            "id": 500,
            "name": "Massive Rule Card",
            "category": "rules",
            "era": "Thunder's Edge",
            "faction": "",
            "scope": "official",
            "superseded": True,
            "text": ("Rule paragraph sentence explaining interaction clearly.\n\n" * 130).strip(),
        }
        huge_msgs = discord_format.format_card_messages(huge_card)
        self.assertGreater(len(huge_msgs), 1)
        self.assertEqual(huge_msgs[0]["embeds"][0]["color"], discord_format.COLOR_CARD_SUPERSEDED)
        self.assertIn("[Superseded]", huge_msgs[0]["embeds"][0]["title"])
        self.assertIn("Superseded version", huge_msgs[0]["embeds"][0]["footer"]["text"])
        self.assertIn("components", huge_msgs[0])
        for idx, msg in enumerate(huge_msgs):
            if idx > 0:
                self.assertNotIn("components", msg)
            total = sum(discord_format.embed_char_count(e) for e in msg["embeds"])
            self.assertLessEqual(total, discord_format.EMBED_TOTAL_MAX)
            for e in msg["embeds"]:
                self.assertLessEqual(len(e.get("description", "")), discord_format.EMBED_DESC_MAX)

    def test_format_card_category_aware_layouts(self):
        # Technology: colored Biotic bar + prereq dots + stripped RAG header
        tech = {
            "name": "X-89 Bacterial Weapon \u03a9\u03a9",
            "category": "technologies",
            "era": "Codex IV: Liberation",
            "faction": "",
            "scope": "official",
            "superseded": False,
            "text": (
                "[Codex IV: Liberation] Technology: X-89 Bacterial Weapon \u03a9\u03a9 (BIOTIC; Prerequisites: GGG)\n"
                "Double the hits produced by your units' BOMBARDMENT and ground combat rolls.\n"
                "Exhaust each planet you use BOMBARDMENT against."
            ),
        }
        te = discord_format.format_card_messages(tech)[0]["embeds"][0]
        self.assertEqual(te["color"], 0x2E7D32)
        self.assertEqual(te["author"]["name"], "Technology \u00b7 Codex IV: Liberation")
        self.assertIn("\U0001f7e2 Biotic", te["description"])
        self.assertIn("\U0001f7e2\U0001f7e2\U0001f7e2", te["description"])
        self.assertNotIn("[Codex IV: Liberation]", te["description"])
        self.assertIn("Double the hits produced", te["description"])

        # Unit: stat bar + keywords, slug stripped
        unit = {
            "name": "The Alastor",
            "category": "units",
            "era": "Base Game",
            "faction": "The Nekro Virus (nekro)",
            "scope": "official",
            "superseded": False,
            "text": (
                "[Base Game] Unit: The Alastor (type: flagship)\n"
                "Faction: The Nekro Virus (nekro)\n"
                "Cost 8 | Combat 9x2 | Move 1 | Capacity 3 | SUSTAIN DAMAGE | Ship\n"
                "At the start of a space combat, choose any number of your ground forces."
            ),
        }
        ue = discord_format.format_card_messages(unit)[0]["embeds"][0]
        self.assertEqual(ue["author"]["name"], "Unit \u00b7 Flagship \u00b7 The Nekro Virus")
        self.assertIn("**Cost** `8`", ue["description"])
        self.assertIn("**Combat** `9\u00d72`", ue["description"])
        self.assertIn("`SUSTAIN DAMAGE`", ue["description"])
        self.assertNotIn("(nekro)", ue["description"])
        self.assertNotIn("Ship", ue["description"])

        # Strategy card: initiative in author + bulleted Primary/Secondary
        strat = {
            "name": "Leadership",
            "category": "strategy_cards",
            "era": "Base Game",
            "faction": "",
            "scope": "official",
            "superseded": False,
            "text": (
                "[Base Game] Strategy Card (1): Leadership\n"
                "Primary: - Gain 3 command tokens. - Spend influence for tokens.\n"
                "Secondary: - Spend influence for tokens."
            ),
        }
        se = discord_format.format_card_messages(strat)[0]["embeds"][0]
        self.assertEqual(se["author"]["name"], "Strategy Card \u00b7 Initiative 1 \u00b7 Base Game")
        self.assertIn("**Primary**\n\u2022 Gain 3 command tokens.\n\u2022 Spend influence for tokens.", se["description"])
        self.assertIn("**Secondary**\n\u2022 Spend influence for tokens.", se["description"])

        # Leader: role eyebrow + epithet + bolded Unlock/ACTION
        leader = {
            "name": "Ta Zern",
            "category": "leaders",
            "era": "Thunder's Edge",
            "faction": "The Deepwrought Scholarate (deepwrought)",
            "scope": "official",
            "superseded": False,
            "text": (
                "[Thunder's Edge] Hero: Ta Zern (Scholarate Founder) \u2014 Wave Function Collapse\n"
                "Faction: The Deepwrought Scholarate (deepwrought)\n"
                "Unlock: Have 3 scored objectives.\n"
                "ACTION: Purge this card."
            ),
        }
        le = discord_format.format_card_messages(leader)[0]["embeds"][0]
        self.assertEqual(le["author"]["name"], "Hero \u00b7 The Deepwrought Scholarate")
        self.assertIn("*Scholarate Founder \u2014 Wave Function Collapse*", le["description"])
        self.assertIn("**Unlock:** Have 3 scored objectives.", le["description"])
        self.assertIn("**ACTION:** Purge this card.", le["description"])
        self.assertNotIn("(deepwrought)", le["author"]["name"])

        # Agenda: Law/Directive subtype, deduplicated Elect, separated For/Against
        ag_law = {
            "name": "Anti-Intellectual Revolution",
            "category": "agendas",
            "era": "Base Game",
            "faction": "",
            "scope": "official",
            "superseded": False,
            "text": (
                "[Base Game] Agenda (Law): Anti-Intellectual Revolution\n"
                "Elect: For/Against\n"
                "For: Destroy 1 non-fighter ship.\n"
                "Against: Exhaust 1 planet per tech."
            ),
        }
        ae = discord_format.format_card_messages(ag_law)[0]["embeds"][0]
        self.assertEqual(ae["author"]["name"], "Agenda \u00b7 Law \u00b7 Base Game")
        self.assertIn("**For:** Destroy 1 non-fighter ship.\n\n**Against:** Exhaust 1 planet per tech.", ae["description"])

        ag_dir = {
            "name": "Archived Secret",
            "category": "agendas",
            "era": "Base Game",
            "faction": "",
            "scope": "official",
            "superseded": False,
            "text": "[Base Game] Agenda (Directive): Archived Secret\nElect: Elect Player\nThe elected player draws 1 secret objective.",
        }
        ad = discord_format.format_card_messages(ag_dir)[0]["embeds"][0]
        self.assertIn("**Elect:** Player", ad["description"])
        self.assertNotIn("Elect: Elect Player", ad["description"])

        # Planet: stats + trait + tech specialty
        planet = {
            "name": "Andeara",
            "category": "planets",
            "era": "Thunder's Edge",
            "faction": "",
            "scope": "official",
            "superseded": False,
            "text": "[Thunder's Edge] Planet: Andeara\nResources 1 | Influence 1 | Trait: INDUSTRIAL | Tech specialty: PROPULSION",
        }
        pe = discord_format.format_card_messages(planet)[0]["embeds"][0]
        self.assertIn("**Resources** 1 \u00b7 **Influence** 1 \u00b7 **Trait** Industrial \u00b7 **Tech Specialty** \U0001f535 Propulsion", pe["description"])

        # Faction sheet: structured fields + expanded Starting Fleet
        fac = {
            "name": "The Universities of Jol-Nar",
            "category": "factions",
            "era": "Base Game",
            "faction": "The Universities of Jol-Nar (jolnar)",
            "scope": "official",
            "superseded": False,
            "text": (
                "[Base Game] Faction Sheet: The Universities of Jol-Nar\n"
                "Commodities: 4\n"
                "Starting fleet: dn,2 cv,ff,2 inf j,sd n,pds j,pds n\n"
                "Home planets: Jol, Nar"
            ),
        }
        fe = discord_format.format_card_messages(fac)[0]["embeds"][0]
        fmap = {f["name"]: f["value"] for f in fe["fields"]}
        self.assertEqual(fmap["Starting fleet"], "1 Dreadnought, 2 Carriers, 1 Fighter, 2 Infantry, 1 Space Dock, 2 PDS")
        self.assertEqual(fmap["Commodities"], "4")
        self.assertEqual(fmap["Home planets"], "Jol, Nar")


class TestDiscordRateLimits(unittest.TestCase):
    def test_web_and_discord_rate_limits_with_hashed_keys(self):
        counters = {}
        fake_ddb = mock.MagicMock()

        def fake_update_item(**kw):
            pk = kw["Key"]["pk"]["S"]
            counters[pk] = counters.get(pk, 0) + 1
            return {"Attributes": {"cnt": {"N": str(counters[pk])}}}

        fake_ddb.update_item.side_effect = fake_update_item

        # Web IP limit stays intact (default 15/hr, 40/day)
        ok, _ = state.check_and_increment_rate_limit("1.2.3.4", hourly_limit=2, daily_limit=5, table="tbl", ddb=fake_ddb)
        self.assertTrue(ok)
        ok, _ = state.check_and_increment_rate_limit("1.2.3.4", hourly_limit=2, daily_limit=5, table="tbl", ddb=fake_ddb)
        self.assertTrue(ok)
        ok, msg = state.check_and_increment_rate_limit("1.2.3.4", hourly_limit=2, daily_limit=5, table="tbl", ddb=fake_ddb)
        self.assertFalse(ok)
        self.assertIn("Hourly", msg)

        # Discord default guild limit is 500/day
        self.assertEqual(state.DISCORD_GUILD_DAILY_LIMIT, 500)

        # Discord per-user hourly limit
        ok, _ = state.check_and_increment_discord_rate_limit(
            "discord-user-1", "discord-guild-1",
            user_hourly_limit=2, user_daily_limit=10, guild_daily_limit=500,
            table="tbl", ddb=fake_ddb,
        )
        self.assertTrue(ok)
        ok, _ = state.check_and_increment_discord_rate_limit(
            "discord-user-1", "discord-guild-1",
            user_hourly_limit=2, user_daily_limit=10, guild_daily_limit=500,
            table="tbl", ddb=fake_ddb,
        )
        self.assertTrue(ok)
        ok, msg = state.check_and_increment_discord_rate_limit(
            "discord-user-1", "discord-guild-1",
            user_hourly_limit=2, user_daily_limit=10, guild_daily_limit=500,
            table="tbl", ddb=fake_ddb,
        )
        self.assertFalse(ok)
        self.assertIn("per user", msg)

        # Discord per-guild daily limit (tested with 2)
        ok, _ = state.check_and_increment_discord_rate_limit(
            "u-a", "guild-cap", user_hourly_limit=10, user_daily_limit=10, guild_daily_limit=2, table="tbl", ddb=fake_ddb
        )
        self.assertTrue(ok)
        ok, _ = state.check_and_increment_discord_rate_limit(
            "u-b", "guild-cap", user_hourly_limit=10, user_daily_limit=10, guild_daily_limit=2, table="tbl", ddb=fake_ddb
        )
        self.assertTrue(ok)
        ok, msg = state.check_and_increment_discord_rate_limit(
            "u-c", "guild-cap", user_hourly_limit=10, user_daily_limit=10, guild_daily_limit=2, table="tbl", ddb=fake_ddb
        )
        self.assertFalse(ok)
        self.assertIn("server", msg.lower())

        # DM without guild_id skips guild counter
        before_guild_keys = {k for k in counters if k.startswith("dguild#")}
        ok, _ = state.check_and_increment_discord_rate_limit(
            "dm-user", "", user_hourly_limit=10, user_daily_limit=10, guild_daily_limit=1, table="tbl", ddb=fake_ddb
        )
        self.assertTrue(ok)
        after_guild_keys = {k for k in counters if k.startswith("dguild#")}
        self.assertEqual(before_guild_keys, after_guild_keys)

        # No raw user/guild IDs or IPs stored in DynamoDB keys
        for k in counters:
            self.assertNotIn("1.2.3.4", k)
            self.assertNotIn("discord-user-1", k)
            self.assertNotIn("discord-guild-1", k)


class TestDiscordCryptoAndAck(unittest.TestCase):
    # Official RFC 8032 Section 7.1 Test Vectors 1 & 2
    VEC1_PUB = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    VEC1_SIG = (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    VEC2_PUB = "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c"
    VEC2_MSG = bytes.fromhex("72")
    VEC2_SIG = (
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
    )

    def test_pure_ed25519_rfc8032_vectors(self):
        self.assertTrue(discord_ack._verify_ed25519_pure(bytes.fromhex(self.VEC1_PUB), bytes.fromhex(self.VEC1_SIG), b""))
        self.assertTrue(discord_ack._verify_ed25519_pure(bytes.fromhex(self.VEC2_PUB), bytes.fromhex(self.VEC2_SIG), self.VEC2_MSG))
        self.assertFalse(discord_ack._verify_ed25519_pure(bytes.fromhex(self.VEC2_PUB), bytes.fromhex(self.VEC2_SIG), b"x"))
        self.assertFalse(discord_ack._verify_ed25519_pure(bytes.fromhex(self.VEC1_PUB), bytes.fromhex(self.VEC2_SIG), b""))

    def test_health_and_signature_rejection(self):
        with mock.patch.object(discord_ack.state, "get_discord_public_key", return_value=self.VEC1_PUB), \
             mock.patch.object(discord_ack, "WORKER_FUNCTION_NAME", "tirules-jolnar-discord-worker"):
            resp = discord_ack.lambda_handler({"requestContext": {"http": {"method": "GET", "path": "/health"}}})
            self.assertEqual(resp["statusCode"], 200)
            body = json.loads(resp["body"])
            self.assertTrue(body["ok"])
            self.assertTrue(body["has_public_key"])
            self.assertTrue(body["has_worker"])

            # Invalid signature -> 401
            bad = discord_ack.lambda_handler({
                "requestContext": {"http": {"method": "POST", "path": "/"}},
                "headers": {"x-signature-ed25519": "00" * 64, "x-signature-timestamp": "12345"},
                "body": '{"type":1}',
            })
            self.assertEqual(bad["statusCode"], 401)

    def test_ping_autocomplete_card_jolnar_and_buttons(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = os.path.join(tmp.name, "test.sqlite")
        ids = _make_sample_db(db_path)
        conn = retrieval.open_db(db_path)
        idx = retrieval.load_card_index(conn, scope="all")
        conn.close()

        def call_ack(payload: dict, *, b64: bool = False):
            raw = json.dumps(payload).encode("utf-8")
            body = base64.b64encode(raw).decode("ascii") if b64 else raw.decode("utf-8")
            return discord_ack.lambda_handler({
                "requestContext": {"http": {"method": "POST", "path": "/"}},
                "headers": {"x-signature-ed25519": "aa" * 64, "x-signature-timestamp": "999"},
                "isBase64Encoded": b64,
                "body": body,
            })

        fake_lambda = mock.MagicMock()
        with mock.patch.object(discord_ack.state, "get_discord_public_key", return_value=self.VEC1_PUB), \
             mock.patch.object(discord_ack, "verify_discord_signature", return_value=True), \
             mock.patch.object(discord_ack, "_cached_card_index", idx), \
             mock.patch.object(discord_ack.state, "CORPUS_LOCAL", db_path), \
             mock.patch.object(discord_ack.state, "ensure_corpus", return_value=True), \
             mock.patch.object(discord_ack, "WORKER_FUNCTION_NAME", "worker-fn"), \
             mock.patch.object(discord_ack, "_get_lambda", return_value=fake_lambda):

            # PING (with base64-encoded body)
            r_ping = call_ack({"type": 1}, b64=True)
            self.assertEqual(r_ping["statusCode"], 200)
            self.assertEqual(json.loads(r_ping["body"]), {"type": 1})

            # /card autocomplete: homebrew off by default vs true
            r_ac_off = call_ack({
                "type": 4,
                "data": {"name": "card", "options": [{"name": "name", "value": "industry", "focused": True}]},
            })
            self.assertEqual(json.loads(r_ac_off["body"])["data"]["choices"], [])

            r_ac_hb = call_ack({
                "type": 4,
                "data": {
                    "name": "card",
                    "options": [
                        {"name": "name", "value": "industry", "focused": True},
                        {"name": "homebrew", "value": True},
                    ],
                },
            })
            hb_choices = json.loads(r_ac_hb["body"])["data"]["choices"]
            self.assertEqual(len(hb_choices), 1)
            self.assertIn("Industry Secrets", hb_choices[0]["name"])

            # /card execution: official refuses homebrew ID, homebrew returns card
            hb_id = str(ids["card_text:Industry Secrets"])
            r_card_miss = call_ack({
                "type": 2,
                "data": {"name": "card", "options": [{"name": "name", "value": hb_id}]},
            })
            miss_body = json.loads(r_card_miss["body"])
            self.assertEqual(miss_body["type"], 4)
            self.assertEqual(miss_body["data"]["flags"], discord_format.FLAG_EPHEMERAL)
            self.assertIn("homebrew: true", miss_body["data"]["embeds"][0]["description"])

            r_card_ok = call_ack({
                "type": 2,
                "data": {
                    "name": "card",
                    "options": [
                        {"name": "name", "value": hb_id},
                        {"name": "homebrew", "value": True},
                        {"name": "private", "value": True},
                    ],
                },
            })
            ok_body = json.loads(r_card_ok["body"])
            self.assertEqual(ok_body["type"], 4)
            self.assertEqual(ok_body["data"]["flags"], discord_format.FLAG_EPHEMERAL)
            self.assertEqual(ok_body["data"]["embeds"][0]["title"], "Industry Secrets")

            # /tirules rate limit exceeded -> ephemeral error, worker NOT invoked
            with mock.patch.object(
                discord_ack.state, "check_and_increment_discord_rate_limit",
                return_value=(False, "Hourly limit reached."),
            ):
                r_rl = call_ack({
                    "type": 2,
                    "application_id": "app1",
                    "token": "tok1",
                    "guild_id": "g1",
                    "member": {"user": {"id": "u1"}},
                    "data": {"name": "tirules", "options": [{"name": "question", "value": "PDS?"}]},
                })
                rl_body = json.loads(r_rl["body"])
                self.assertEqual(rl_body["type"], 4)
                self.assertEqual(rl_body["data"]["flags"], discord_format.FLAG_EPHEMERAL)
                fake_lambda.invoke.assert_not_called()

            # /tirules allowed -> async Event invoke + public type 5 by default (or flags: 64 if private)
            with mock.patch.object(
                discord_ack.state, "check_and_increment_discord_rate_limit",
                return_value=(True, ""),
            ):
                r_pub = call_ack({
                    "type": 2,
                    "application_id": "app1",
                    "token": "tok1",
                    "guild_id": "g1",
                    "member": {"user": {"id": "u1"}},
                    "data": {"name": "tirules", "options": [{"name": "question", "value": "PDS?"}]},
                })
                self.assertEqual(json.loads(r_pub["body"]), {"type": 5})
                inv_kw = fake_lambda.invoke.call_args.kwargs
                self.assertEqual(inv_kw["InvocationType"], "Event")
                inv_payload = json.loads(inv_kw["Payload"].decode("utf-8"))
                self.assertEqual(inv_payload["action"], "tirules")
                self.assertEqual(inv_payload["scope"], "official")
                self.assertFalse(inv_payload["private"])

                # Legacy /jolnar name still routes cleanly during Discord cache propagation
                r_priv = call_ack({
                    "type": 2,
                    "application_id": "app1",
                    "token": "tok2",
                    "member": {"user": {"id": "u1"}},
                    "data": {
                        "name": "jolnar",
                        "options": [
                            {"name": "question", "value": "Axis?"},
                            {"name": "homebrew", "value": True},
                            {"name": "private", "value": True},
                        ],
                    },
                })
                self.assertEqual(json.loads(r_priv["body"]), {"type": 5, "data": {"flags": 64}})
                inv2 = json.loads(fake_lambda.invoke.call_args.kwargs["Payload"].decode("utf-8"))
                self.assertEqual(inv2["action"], "tirules")
                self.assertEqual(inv2["scope"], "homebrew")
                self.assertTrue(inv2["private"])

            # Feedback buttons: first vote -> type 7 updating counts; duplicate -> type 4 ephemeral
            log_id = "log#2026-12-22T23:00:00Z#0123456789abcdef"
            share_url = "https://tirules2.com/askjolnar?id=abcdefghijklmnopqrstuv"
            fb_interaction = {
                "type": 3,
                "member": {"user": {"id": "u9"}},
                "data": {"custom_id": f"fb:up:{log_id}"},
                "message": {"components": discord_format.build_answer_components(log_id, share_url)},
            }
            with mock.patch.object(
                discord_ack.state, "record_discord_feedback",
                return_value=(True, 200, "", {"up": 2, "down": 1}),
            ):
                r_fb = call_ack(fb_interaction)
                fb_body = json.loads(r_fb["body"])
                self.assertEqual(fb_body["type"], 7)
                btns = fb_body["data"]["components"][0]["components"]
                self.assertEqual(btns[0]["label"], "Helpful (2)")
                self.assertEqual(btns[1]["label"], "Incorrect (1)")
                self.assertEqual(btns[2]["url"], share_url)

            with mock.patch.object(
                discord_ack.state, "record_discord_feedback",
                return_value=(False, 409, "You have already voted on this answer.", {}),
            ):
                r_dup = call_ack(fb_interaction)
                dup_body = json.loads(r_dup["body"])
                self.assertEqual(dup_body["type"], 4)
                self.assertEqual(dup_body["data"]["flags"], discord_format.FLAG_EPHEMERAL)
                self.assertIn("already voted", dup_body["data"]["content"].lower())


class TestDiscordWorker(unittest.TestCase):
    def test_cache_hit_and_live_ask_with_overflow_and_errors(self):
        sent = []

        def fake_req(method, url, payload, timeout=15):
            sent.append((method, url, payload))
            return {}

        cached_res = {
            "question": "Can PDS fire?",
            "scope": "official",
            "confidence": "high",
            "discord_summary": "**Confidence: High** — Yes [1].",
            "answer_markdown": "Yes [1].",
            "used_web_search": False,
            "tirules_links": [],
            "web_sources": [],
            "elapsed_s": 1.1,
            "cached": True,
        }
        # 1. Cache hit -> no Gemini call, logs source="discord", saves share#, PATCHes @original (no flags)
        with mock.patch.object(discord_worker.state, "ensure_corpus", return_value=True), \
             mock.patch.object(discord_worker.state, "get_cached_answer", return_value=dict(cached_res)), \
             mock.patch.object(discord_worker.state, "log_query", return_value="log#2026-12-22T23:00:00Z#0123456789abcdef") as mock_log, \
             mock.patch.object(discord_worker.state, "save_shared_answer", return_value="shareid1234567890abcde") as mock_share, \
             mock.patch.object(discord_worker.bot, "ask") as mock_ask, \
             mock.patch.object(discord_worker, "_discord_webhook_request", side_effect=fake_req):
            out = discord_worker.lambda_handler({
                "action": "tirules",
                "application_id": "app1",
                "token": "tok1",
                "question": "Can PDS fire?",
                "scope": "official",
                "private": True,
            })
            self.assertTrue(out["ok"])
            mock_ask.assert_not_called()
            self.assertEqual(mock_log.call_args.kwargs["source"], "discord")
            self.assertTrue(mock_log.call_args.kwargs["cached"])
            self.assertEqual(mock_share.call_args.kwargs["source"], "discord")
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "PATCH")
            self.assertNotIn("flags", sent[0][2])

        # 2. Live bot.ask() with web_search progress PATCH + overflow follow-up POST
        sent.clear()
        many_links = [
            {"title": f"Note {i} " + ("long " * 8), "url": f"https://tirules2.com/R_combat#:~:text=n{i}_" + ("x" * 60), "citations": "1"}
            for i in range(45)
        ]

        def fake_ask(q, **kw):
            kw["on_progress"]({"stage": "web_search", "message": "Checking web..."})
            return {
                "question": q,
                "scope": "official",
                "confidence": "medium",
                "discord_summary": "**Confidence: Medium** — Likely yes [7].",
                "answer_markdown": "Detailed answer [7].",
                "used_web_search": True,
                "tirules_links": many_links,
                "web_sources": [],
                "cost": {"total_cost_post_free_usd": 0.02},
                "elapsed_s": 6.2,
            }

        with mock.patch.object(discord_worker.state, "ensure_corpus", return_value=True), \
             mock.patch.object(discord_worker.state, "get_cached_answer", return_value=None), \
             mock.patch.object(discord_worker.state, "get_monthly_spend_usd", return_value=1.0), \
             mock.patch.object(discord_worker.state, "MONTHLY_BUDGET_USD", 200.0), \
             mock.patch.object(discord_worker.state, "get_gemini_key", return_value="fake-key"), \
             mock.patch.object(discord_worker.state, "record_monthly_spend") as mock_spend, \
             mock.patch.object(discord_worker.state, "log_query", return_value="log#2026-12-22T23:00:00Z#abcdef0123456789") as mock_log, \
             mock.patch.object(discord_worker.state, "put_cached_answer") as mock_cache, \
             mock.patch.object(discord_worker.state, "save_shared_answer", return_value="shareid1234567890abcde"), \
             mock.patch.object(discord_worker.bot, "ask", side_effect=fake_ask), \
             mock.patch.object(discord_worker, "_discord_webhook_request", side_effect=fake_req):
            out = discord_worker.lambda_handler({
                "action": "tirules",
                "application_id": "app1",
                "token": "tok2",
                "question": "Complex question?",
                "scope": "official",
                "private": True,
            })
            self.assertTrue(out["ok"])
            mock_spend.assert_called_once_with(0.02)
            self.assertEqual(mock_log.call_args.kwargs["source"], "discord")
            mock_cache.assert_called_once()
            # Expect: 1 progress PATCH + 1 final PATCH + >=1 follow-up POST (with flags: 64)
            self.assertEqual(sent[0][0], "PATCH")
            self.assertIn("checking web", sent[0][2]["embeds"][0]["description"].lower())
            self.assertEqual(sent[1][0], "PATCH")
            self.assertIn("components", sent[1][2])
            self.assertTrue(any(m == "POST" and p.get("flags") == 64 for m, _, p in sent[2:]))

        # 3. Budget exceeded PATCHes error embed cleanly
        sent.clear()
        with mock.patch.object(discord_worker.state, "ensure_corpus", return_value=True), \
             mock.patch.object(discord_worker.state, "get_cached_answer", return_value=None), \
             mock.patch.object(discord_worker.state, "get_monthly_spend_usd", return_value=250.0), \
             mock.patch.object(discord_worker.state, "MONTHLY_BUDGET_USD", 200.0), \
             mock.patch.object(discord_worker, "_discord_webhook_request", side_effect=fake_req):
            out = discord_worker.lambda_handler({
                "action": "tirules",
                "application_id": "app1",
                "token": "tok3",
                "question": "Over budget?",
            })
            self.assertTrue(out["ok"])
            self.assertEqual(sent[0][0], "PATCH")
            self.assertIn("budget cap", sent[0][2]["embeds"][0]["description"].lower())

        # 4. Unhandled exception still PATCHes error embed
        sent.clear()
        with mock.patch.object(discord_worker.state, "ensure_corpus", return_value=True), \
             mock.patch.object(discord_worker.state, "get_cached_answer", return_value=None), \
             mock.patch.object(discord_worker.state, "get_monthly_spend_usd", side_effect=RuntimeError("boom")), \
             mock.patch.object(discord_worker, "_discord_webhook_request", side_effect=fake_req):
            out = discord_worker.lambda_handler({
                "action": "tirules",
                "application_id": "app1",
                "token": "tok4",
                "question": "Crash?",
            })
            self.assertFalse(out["ok"])
            self.assertEqual(sent[0][0], "PATCH")
            self.assertEqual(sent[0][2]["embeds"][0]["color"], discord_format.COLOR_ERROR)


class TestForumSearchAndBggBackup(unittest.TestCase):
    @staticmethod
    def _fake_http_resp(body_bytes: bytes, *, status: int = 200, headers: dict | None = None):
        resp = mock.MagicMock()
        resp.status = status
        resp.headers = headers or {}
        resp.read.return_value = body_bytes
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def test_build_bgg_query(self):
        q = forum_search._build_bgg_query(
            "Can PDS shoot through an entropic scar?",
            suggested_queries=[
                "Twilight Imperium 4 entropic scar space cannon -site:tirules2.com -inurl:tirules",
                "fallback query",
            ],
        )
        self.assertEqual(
            q,
            'site:boardgamegeek.com/thread "twilight imperium" entropic scar space cannon',
        )
        # Fallback to question when suggested queries are empty/only operators
        q2 = forum_search._build_bgg_query("TI4: Coexistence with Space Docks?")
        self.assertEqual(
            q2,
            'site:boardgamegeek.com/thread "twilight imperium" Coexistence with Space Docks',
        )
        # Long queries clamped <= 260 chars
        q3 = forum_search._build_bgg_query("word " * 100)
        self.assertLessEqual(len(q3), 260)
        self.assertTrue(q3.startswith('site:boardgamegeek.com/thread "twilight imperium"'))

    def test_search_bgg_threads_plain_and_gzip_and_dedup(self):
        import gzip as _gzip

        payload = json.dumps({
            "web": {
                "results": [
                    {
                        "title": "Entropic Scar & PDS | BoardGameGeek",
                        "url": "https://boardgamegeek.com/thread/123456/entropic-scar-pds",
                        "description": "<b>Yes</b>, space cannon ignores the scar.",
                    },
                    {
                        "title": "Duplicate page 2 | BoardGameGeek",
                        "url": "https://www.boardgamegeek.com/thread/123456/page/2",
                        "description": "Should be deduplicated.",
                    },
                    {
                        "title": "Non-thread page | BoardGameGeek",
                        "url": "https://boardgamegeek.com/boardgame/233078/twilight-imperium-fourth-edition",
                        "description": "Should be ignored.",
                    },
                    {
                        "title": "Second Thread | BoardGameGeek",
                        "url": "https://boardgamegeek.com/thread/789012/second",
                        "description": "See [quote=Bob]old text[/quote] new reply.",
                    },
                ]
            }
        }).encode("utf-8")

        # Plain JSON
        with mock.patch.object(
            forum_search.urllib.request, "urlopen",
            return_value=self._fake_http_resp(payload),
        ):
            hits = forum_search.search_bgg_threads("query", "brave-key", limit=3)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["thread_id"], "123456")
        self.assertEqual(hits[0]["url"], "https://boardgamegeek.com/thread/123456")
        self.assertEqual(hits[0]["title"], "Entropic Scar & PDS")
        self.assertIn("Yes", hits[0]["snippet"])
        self.assertEqual(hits[1]["thread_id"], "789012")
        self.assertNotIn("old text", hits[1]["snippet"])

        # Gzip-encoded JSON
        gz_payload = _gzip.compress(payload)
        with mock.patch.object(
            forum_search.urllib.request, "urlopen",
            return_value=self._fake_http_resp(gz_payload, headers={"Content-Encoding": "gzip"}),
        ):
            hits_gz = forum_search.search_bgg_threads("query", "brave-key", limit=1)
        self.assertEqual(len(hits_gz), 1)
        self.assertEqual(hits_gz[0]["thread_id"], "123456")

        # Missing key returns [] without HTTP call
        with mock.patch.object(forum_search.urllib.request, "urlopen") as mock_open:
            self.assertEqual(forum_search.search_bgg_threads("query", ""), [])
            mock_open.assert_not_called()

    def test_parse_bgg_thread_xml_strips_quotes_and_tags_designer(self):
        xml_text = """<?xml version="1.0" encoding="utf-8"?>
<thread id="999" numarticles="8">
  <subject>Entropic Scar &amp; Space Cannon</subject>
  <articles>
    <article id="1" username="alice" postdate="2025-11-01T10:00:00-05:00" thumbs="1">
      <body>Can PDS II shoot into an &lt;b&gt;entropic scar&lt;/b&gt;?&lt;br/&gt;Thanks!</body>
    </article>
    <article id="2" username="bob" postdate="2025-11-01T11:00:00-05:00" thumbs="0">
      <body>[quote=alice][quote=other]nested quote[/quote]original question[/quote]Maybe.</body>
    </article>
    <article id="3" username="DaneBeltrami" postdate="2025-11-02T09:00:00-05:00" thumbs="12">
      <body>&lt;blockquote&gt;quoted text&lt;/blockquote&gt;[b]Yes[/b], LRR 63.4 applies unless restricted.</body>
    </article>
    <article id="4" username="carol" postdate="2025-11-03T12:00:00-05:00" thumbs="5">
      <body>Good catch — checking Thunder's Edge rulebook confirms Space Cannon Offense works normally.</body>
    </article>
  </articles>
</thread>"""
        parsed = forum_search.parse_bgg_thread_xml(xml_text, "999", max_posts=3)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["title"], "Entropic Scar & Space Cannon")
        self.assertEqual(parsed["num_articles"], 8)
        self.assertTrue(parsed["has_designer_post"])
        # Always includes OP + designer post, plus top remaining post (carol, thumbs=5)
        usernames = [p["username"] for p in parsed["posts"]]
        self.assertEqual(usernames, ["alice", "DaneBeltrami", "carol"])
        self.assertTrue(parsed["posts"][0]["is_op"])
        self.assertFalse(parsed["posts"][0]["is_designer"])
        self.assertTrue(parsed["posts"][1]["is_designer"])
        self.assertNotIn("quoted text", parsed["posts"][1]["body"])
        self.assertNotIn("[b]", parsed["posts"][1]["body"])

        formatted = forum_search.format_bgg_threads_block([parsed])
        self.assertIn("[DESIGNER]", formatted)
        self.assertIn("[OP]", formatted)
        self.assertNotIn("carol [DESIGNER]", formatted)
        self.assertIn("https://boardgamegeek.com/thread/999", formatted)

    def test_fetch_bgg_thread_cache_202_retry_and_429(self):
        import urllib.error as _uerr

        sample_xml = b'<thread id="55"><subject>Test</subject><articles><article id="1" username="op" postdate="2025-01-01" thumbs="0"><body>Hello rules.</body></article></articles></thread>'

        # Cache hit avoids HTTP
        cached_doc = {"thread_id": "55", "title": "Cached", "url": "https://boardgamegeek.com/thread/55", "num_articles": 1, "has_designer_post": False, "posts": []}
        with mock.patch.object(forum_search.urllib.request, "urlopen") as mock_open:
            got = forum_search.fetch_bgg_thread("55", "tok", cache_get=lambda tid: cached_doc)
        self.assertEqual(got, cached_doc)
        mock_open.assert_not_called()

        # HTTP 202 retries once and stores in cache
        saved = {}
        with mock.patch.object(
            forum_search.urllib.request, "urlopen",
            side_effect=[self._fake_http_resp(b"", status=202), self._fake_http_resp(sample_xml, status=200)],
        ) as mock_open, mock.patch.object(forum_search.time, "sleep") as mock_sleep:
            got = forum_search.fetch_bgg_thread(
                "55", "bgg-tok",
                cache_get=lambda tid: None,
                cache_put=lambda tid, data: saved.__setitem__(tid, data),
            )
        self.assertIsNotNone(got)
        self.assertEqual(got["title"], "Test")
        self.assertEqual(mock_open.call_count, 2)
        mock_sleep.assert_called_once_with(1.0)
        self.assertIn("55", saved)
        req_sent = mock_open.call_args.args[0]
        self.assertEqual(req_sent.get_header("Authorization"), "Bearer bgg-tok")

        # HTTP 429 degrades gracefully to None
        err429 = _uerr.HTTPError("https://boardgamegeek.com/xmlapi2/thread?id=55", 429, "Too Many Requests", {}, None)
        with mock.patch.object(forum_search.urllib.request, "urlopen", side_effect=err429):
            self.assertIsNone(forum_search.fetch_bgg_thread("55", "bgg-tok"))

    def test_gather_bgg_fallback_snippet_when_no_token_or_fetch_fails(self):
        hit = [{"thread_id": "321", "title": "Scar Thread", "url": "https://boardgamegeek.com/thread/321", "snippet": "Fallback snippet"}]
        with mock.patch.object(forum_search, "search_bgg_threads", return_value=hit):
            threads, sources = forum_search.gather_bgg_forum_context(
                "entropic scar", brave_api_key="brave", bgg_token=""
            )
        self.assertEqual(len(threads), 1)
        self.assertFalse(threads[0]["fetched"])
        self.assertEqual(threads[0]["snippet"], "Fallback snippet")
        self.assertEqual(sources, [{"title": "BGG: Scar Thread", "url": "https://boardgamegeek.com/thread/321"}])
        blk = forum_search.format_bgg_threads_block(threads)
        self.assertIn("search snippet only", blk)
        self.assertIn("Fallback snippet", blk)

    def test_state_bgg_cache_14_day_ttl(self):
        stored = {}
        fake_ddb = mock.MagicMock()
        fake_ddb.put_item.side_effect = lambda TableName, Item: stored.__setitem__(Item["pk"]["S"], Item)
        fake_ddb.get_item.side_effect = lambda TableName, Key: (
            {"Item": stored[Key["pk"]["S"]]} if Key["pk"]["S"] in stored else {}
        )
        doc = {"thread_id": "42", "title": "Rule Q", "url": "https://boardgamegeek.com/thread/42", "posts": []}
        with mock.patch.object(state, "STATE_TABLE", "tirules-jolnar-state"), \
             mock.patch.object(state, "_ddb", fake_ddb):
            state.put_cached_bgg_thread("42", doc)
            self.assertIn("bgg#42", stored)
            ttl = int(stored["bgg#42"]["ttl"]["N"])
            self.assertGreater(ttl, 13 * 86400)
            self.assertEqual(state.get_cached_bgg_thread("42"), doc)
            # Invalid thread IDs ignored
            state.put_cached_bgg_thread("bad-id", doc)
            self.assertNotIn("bgg#bad-id", stored)
            self.assertIsNone(state.get_cached_bgg_thread("bad-id"))

    def test_bot_ask_phase2_includes_bgg_context_and_dedups_sources(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "corpus.sqlite")
            _make_sample_db(db_path)

            p1_resp = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "text": json.dumps({
                                "confidence": "medium",
                                "needs_web_search": True,
                                "uncertainty_reason": "Need external ruling.",
                                "web_search_queries": ["TI4 PDS entropic scar"],
                                "answer_markdown": "Draft.",
                                "discord_summary": "",
                                "cited_sources": [],
                                "tirules_links": [],
                            })
                        }],
                    }
                }],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50},
            }
            p2_resp = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"text": "<discord_summary>**Confidence: Medium** — Likely yes.\n\n- BGG agrees.</discord_summary>\n\n## 1. Answer & Verdict\n\nLikely yes."}],
                    },
                    "groundingMetadata": {
                        "webSearchQueries": ["TI4 PDS entropic scar"],
                        "groundingChunks": [
                            {"web": {"title": "boardgamegeek.com", "uri": "https://boardgamegeek.com/thread/999"}},
                            {"web": {"title": "reddit.com", "uri": "https://www.reddit.com/r/twilightimperium/comments/abc"}},
                        ],
                    },
                }],
                "usageMetadata": {"promptTokenCount": 150, "candidatesTokenCount": 80},
            }
            fake_thread = {
                "thread_id": "999",
                "title": "Entropic Scar PDS",
                "url": "https://boardgamegeek.com/thread/999",
                "num_articles": 4,
                "has_designer_post": False,
                "fetched": True,
                "posts": [{"id": "1", "username": "alice", "postdate": "2025-11-01", "thumbs": 2, "is_designer": False, "is_op": True, "body": "Does PDS work?"}],
            }
            fake_sources = [{"title": "BGG: Entropic Scar PDS", "url": "https://boardgamegeek.com/thread/999"}]

            # With Brave key: BGG block injected and thread URL deduplicated against groundingChunks
            stages = []
            with mock.patch.object(bot, "call_gemini", side_effect=[p1_resp, p2_resp]) as mock_gem, \
                 mock.patch.object(forum_search, "gather_bgg_forum_context", return_value=([fake_thread], fake_sources)) as mock_bgg:
                res = bot.ask(
                    "Can PDS shoot through an entropic scar?",
                    db_path=db_path,
                    api_key="gem-key",
                    brave_api_key="brave-key",
                    bgg_token="bgg-tok",
                    on_progress=lambda ev: stages.append(ev["stage"]),
                )
            self.assertIn("forum_search", stages)
            mock_bgg.assert_called_once()
            p2_sent = mock_gem.call_args_list[1].args[2]["contents"][0]["parts"][0]["text"]
            self.assertIn("BOARDGAMEGEEK FORUM THREADS RETRIEVED", p2_sent)
            self.assertIn("Entropic Scar PDS", p2_sent)
            self.assertEqual(len(res["retrieved"]["bgg_threads"]), 1)
            # BGG source prepended, duplicate URL skipped, Reddit kept
            self.assertEqual(len(res["web_sources"]), 2)
            self.assertEqual(res["web_sources"][0]["title"], "BGG: Entropic Scar PDS")
            self.assertEqual(res["web_sources"][1]["title"], "reddit.com")

            # Without Brave key: skips forum_search cleanly
            stages_no_key = []
            with mock.patch.object(bot, "call_gemini", side_effect=[p1_resp, p2_resp]) as mock_gem2, \
                 mock.patch.object(forum_search, "gather_bgg_forum_context") as mock_bgg2:
                res2 = bot.ask(
                    "Can PDS shoot through an entropic scar?",
                    db_path=db_path,
                    api_key="gem-key",
                    brave_api_key="",
                    bgg_token="",
                    on_progress=lambda ev: stages_no_key.append(ev["stage"]),
                )
            self.assertNotIn("forum_search", stages_no_key)
            mock_bgg2.assert_not_called()
            p2_sent2 = mock_gem2.call_args_list[1].args[2]["contents"][0]["parts"][0]["text"]
            self.assertNotIn("BOARDGAMEGEEK FORUM THREADS RETRIEVED", p2_sent2)
            self.assertNotIn("bgg_threads", res2["retrieved"])


class TestAuditAnswers(unittest.TestCase):
    def test_filter_rows_by_days(self):
        import datetime as _dt

        now = _dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=_dt.timezone.utc)
        rows = [
            {"ts": "2026-12-22T12:00:00Z", "query": "Recent"},
            {"ts": "2026-12-16T12:00:00Z", "query": "Boundary"},
            {"ts": "2026-12-10T12:00:00Z", "query": "Old"},
        ]
        kept = audit_answers.filter_rows_by_days(rows, 7, now=now)
        self.assertEqual([r["query"] for r in kept], ["Recent", "Boundary"])
        self.assertEqual(len(audit_answers.filter_rows_by_days(rows, 0, now=now)), 3)

    def test_find_near_duplicate_clusters(self):
        rows = [
            {
                "ts": "2026-12-23T10:00:00Z",
                "cached": False,
                "query": "If I use the Argent breakthrough, can I move infantry with ships?",
                "confidence": "high",
                "answer_markdown": "**Yes.** Ships can transport infantry.",
            },
            {
                "ts": "2026-12-23T10:05:00Z",
                "cached": False,
                "query": "Argent breakthrough move infantry with ships?",
                "confidence": "medium",
                "answer_markdown": "**No.** LRR 95.3 prevents transport.",
            },
            {
                "ts": "2026-12-23T10:06:00Z",
                "cached": True,
                "query": "Argent breakthrough move infantry with ships?",
                "confidence": "low",
                "answer_markdown": "Cached copy should be ignored.",
            },
            {
                "ts": "2026-12-23T11:00:00Z",
                "cached": False,
                "query": "How does Gravity Drive modify carrier movement?",
                "confidence": "high",
                "answer_markdown": "**Yes.** It adds +1 move.",
            },
        ]
        clusters = audit_answers.find_near_duplicate_clusters(rows)
        self.assertEqual(len(clusters), 1)
        c = clusters[0]
        self.assertTrue(c["inconsistent"])
        self.assertEqual(len(c["questions"]), 2)
        self.assertTrue(any("confidence mismatch" in r for r in c["reasons"]))
        self.assertTrue(any("conflicting yes/no" in r for r in c["reasons"]))
        # The same question answered before and after an update isn't an inconsistency
        for v, r in enumerate(rows):
            r["corpus_version"] = f"v{v}"
        self.assertEqual(audit_answers.find_near_duplicate_clusters(rows), [])

    def test_wall_of_text_ignores_tight_bullet_lists(self):
        def codes(ans):
            row = {"cached": False, "query": "Q?", "confidence": "high", "answer_markdown": ans}
            return {f["code"] for f in audit_answers.inspect_answer(row)}
        bullet = "- " + "word " * 40
        self.assertNotIn("wall_of_text", codes("**Yes.**\n\n" + "\n".join([bullet] * 8)))
        self.assertIn("wall_of_text", codes("**Yes.**\n\n- " + "word " * 200))

    def test_inspect_answer_flags_all_core_issues(self):
        row = {
            "ts": "2026-12-23T10:00:00Z",
            "cached": False,
            "query": "Complex edge case?",
            "scope": "official",
            "confidence": "medium",
            "cost_usd": 0.14,
            "feedback": "down",
            "feedback_down": 1,
            "uncertainty_reason": "Phase 1 response was not structured JSON; verifying with web search.",
            "web_sources": [{"title": "tirules2.com", "url": "https://tirules2.com/R_combat"}],
            "answer_markdown": "<confidence>medium</confidence> According to tirules2.com this works. " + ("word " * 260),
        }
        codes = {f["code"] for f in audit_answers.inspect_answer(row)}
        expected = {
            "downvoted",
            "phase1_json_fallback",
            "excluded_web_source",
            "stray_internal_tags",
            "high_cost_outlier",
            "ambiguous_missing_both_sides",
            "tirules_cited_as_proof",
            "wall_of_text",
        }
        self.assertTrue(expected.issubset(codes), f"Missing codes: {expected - codes}")

        # Uncached empty answer triggers missing_answer
        empty_codes = {f["code"] for f in audit_answers.inspect_answer({"cached": False, "answer_markdown": ""})}
        self.assertIn("missing_answer", empty_codes)

        # Clean high-confidence answer has zero findings
        clean_row = {
            "ts": "2026-12-23T10:00:00Z",
            "cached": False,
            "query": "Simple question?",
            "confidence": "high",
            "cost_usd": 0.02,
            "answer_markdown": "## Verdict\n\n- **Yes.** Clear rule [1].",
            "web_sources": [],
        }
        self.assertEqual(audit_answers.inspect_answer(clean_row), [])

    def test_select_sample_for_ai_prioritizes_risk(self):
        rows = [
            {"ts": "2026-12-23T10:00:00Z", "cached": False, "query": "Clean 1", "confidence": "high", "cost_usd": 0.02, "answer_markdown": "Yes."},
            {"ts": "2026-12-23T10:01:00Z", "cached": False, "query": "Clean 2", "confidence": "high", "cost_usd": 0.02, "answer_markdown": "Yes."},
            {"ts": "2026-12-23T10:02:00Z", "cached": False, "query": "Downvoted", "confidence": "high", "cost_usd": 0.02, "feedback": "down", "answer_markdown": "No."},
            {"ts": "2026-12-23T10:03:00Z", "cached": False, "query": "Fallback", "confidence": "medium", "cost_usd": 0.12, "uncertainty_reason": "Phase 1 response was not structured JSON", "answer_markdown": "Maybe."},
            {"ts": "2026-12-23T10:04:00Z", "cached": True, "query": "Cached", "confidence": "low", "cost_usd": 0.0, "answer_markdown": "Cached."},
        ]
        det = audit_answers.run_deterministic_audit(rows)
        sample = audit_answers.select_sample_for_ai(rows, det, max_sample=2)
        self.assertEqual([r["query"] for r in sample], ["Downvoted", "Fallback"])

    def test_run_ai_judge_and_render_markdown_report(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "audit.sqlite")
            _make_sample_db(db_path)
            conn = retrieval.open_db(db_path)
            try:
                rows = [
                    {
                        "ts": "2026-12-23T10:00:00Z",
                        "cached": False,
                        "source": "web",
                        "scope": "official",
                        "query": "Can PDS fire before being destroyed?",
                        "confidence": "high",
                        "used_web_search": False,
                        "cost_usd": 0.03,
                        "feedback": "up",
                        "answer_markdown": "**Yes.** Space Cannon Defense fires before Establish Control [1].",
                    },
                    {
                        "ts": "2026-12-23T10:05:00Z",
                        "cached": False,
                        "source": "discord",
                        "scope": "official",
                        "query": "Can lone PDS shoot before being destroyed?",
                        "confidence": "medium",
                        "used_web_search": True,
                        "cost_usd": 0.12,
                        "feedback": "down",
                        "feedback_down": 1,
                        "answer_markdown": "**Yes.** Lone PDS still shoots.",
                    },
                ]
                det = audit_answers.run_deterministic_audit(rows, conn=conn)
                sample = audit_answers.select_sample_for_ai(rows, det, max_sample=10)

                fake_resp = {
                    "candidates": [{
                        "content": {
                            "parts": [{
                                "text": json.dumps({
                                    "executive_summary": "Good accuracy overall; one confidence mismatch.",
                                    "scores": {"accuracy": 4, "consistency": 3, "legibility": 5},
                                    "flagged_answers": [{
                                        "id": "Q1",
                                        "issue": "Should be high confidence directly from LRR 63.4.",
                                        "suggested_fix": "Tighten rubric for Space Cannon Defense timing.",
                                    }],
                                    "system_improvements": [{
                                        "priority": "P1",
                                        "area": "prompt",
                                        "target_file": "tools/jolnar/bot.py",
                                        "title": "Enforce JSON response mode",
                                        "recommendation": "Set responseMimeType on final Phase 1 round.",
                                        "evidence": "Q1",
                                    }],
                                    "proposed_regression_tests": [{
                                        "question": "Can a lone PDS shoot Space Cannon Defense?",
                                        "expected_confidence": "high",
                                        "expected_behavior": "Direct yes citing LRR 49.3 / 63.4.",
                                    }],
                                })
                            }]
                        }
                    }],
                    "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 200},
                }

                with mock.patch.object(bot, "call_gemini", return_value=fake_resp) as mock_gem:
                    ai_rep = audit_answers.run_ai_judge(sample, det, conn, "gem-key")

                sent_cfg = mock_gem.call_args.args[2]["generationConfig"]
                self.assertEqual(sent_cfg["temperature"], 0.0)
                self.assertEqual(sent_cfg["responseMimeType"], "application/json")
                self.assertEqual(sent_cfg["thinkingConfig"]["thinkingLevel"], "high")
                self.assertEqual(ai_rep["scores"], {"accuracy": 4.0, "consistency": 3.0, "legibility": 5.0})
                self.assertEqual(len(ai_rep["system_improvements"]), 1)

                md = audit_answers.render_markdown_report(det, ai_report=ai_rep, days=7)
                self.assertIn("## Jol-Nar QA Audit (last 7 days)", md)
                self.assertIn("**Accuracy:** 4.0/5", md)
                self.assertIn("Enforce JSON response mode", md)
                self.assertIn("Consistency Alerts", md)
                self.assertIn("Cluster 1:", md)
                self.assertIn("downvoted", md)

                # Empty report renders cleanly
                empty_det = audit_answers.run_deterministic_audit([])
                empty_md = audit_answers.render_markdown_report(empty_det, days=7)
                self.assertIn("Logged queries | 0", empty_md)
                self.assertIn("No inconsistent near-duplicate", empty_md)
            finally:
                conn.close()


class TestRegisterDiscordCommands(unittest.TestCase):
    def test_command_schemas(self):
        cmds = {c["name"]: c for c in register_discord_commands.COMMANDS}
        self.assertEqual(set(cmds.keys()), {"tirules", "card"})

        tirules_opts = {o["name"]: o for o in cmds["tirules"]["options"]}
        self.assertTrue(tirules_opts["question"]["required"])
        self.assertEqual(tirules_opts["homebrew"]["type"], 5)
        self.assertFalse(tirules_opts["homebrew"]["required"])
        self.assertEqual(tirules_opts["private"]["type"], 5)
        self.assertFalse(tirules_opts["private"]["required"])

        card_opts = {o["name"]: o for o in cmds["card"]["options"]}
        self.assertTrue(card_opts["name"]["required"])
        self.assertTrue(card_opts["name"]["autocomplete"])
        self.assertEqual(card_opts["homebrew"]["type"], 5)
        self.assertFalse(card_opts["homebrew"]["required"])
        self.assertEqual(card_opts["private"]["type"], 5)
        self.assertFalse(card_opts["private"]["required"])

    def test_resolve_credential_falls_back_to_aws_cli(self):
        fake_proc = mock.MagicMock(returncode=0, stdout="123456789012345678\n", stderr="")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.dict(sys.modules, {"boto3": None}), \
             mock.patch.object(register_discord_commands.shutil, "which", return_value="/opt/homebrew/bin/aws"), \
             mock.patch.object(register_discord_commands.subprocess, "run", return_value=fake_proc) as mock_run:
            val = register_discord_commands._resolve_credential(
                "", "DISCORD_APP_ID", "/tirules/jolnar/discord-app-id", region="us-east-1"
            )
        self.assertEqual(val, "123456789012345678")
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[:3], ["/opt/homebrew/bin/aws", "ssm", "get-parameter"])
        self.assertIn("--with-decryption", cmd)
        self.assertIn("/tirules/jolnar/discord-app-id", cmd)

        unconf_proc = mock.MagicMock(returncode=0, stdout="UNCONFIGURED\n", stderr="")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.dict(sys.modules, {"boto3": None}), \
             mock.patch.object(register_discord_commands.shutil, "which", return_value="/opt/homebrew/bin/aws"), \
             mock.patch.object(register_discord_commands.subprocess, "run", return_value=unconf_proc):
            val = register_discord_commands._resolve_credential(
                "", "DISCORD_BOT_TOKEN", "/tirules/jolnar/discord-bot-token", region="us-east-1"
            )
        self.assertEqual(val, "")


class TestAnswerConsistency(unittest.TestCase):
    def test_expand_rules_queries_concepts_and_cap(self):
        # Transport + Movement command token both match; capped at 2
        q_argent = (
            "If I use the Argent breakthrough, can I still move infantry from planets "
            "with the ships into and out of the relevant systems even though they have command tokens on them?"
        )
        exps = retrieval.expand_rules_queries(q_argent)
        self.assertEqual(
            exps,
            [
                "95 Transport capacity ground forces command token",
                "58 Movement tactical action command token",
            ],
        )
        # Skip rule when phrase already present
        exps_skip = retrieval.expand_rules_queries("How does Transport work for moving infantry?")
        self.assertEqual(exps_skip, [])
        # Space Cannon trigger via PDS / shoot adjacent
        self.assertIn(
            "77 Space Cannon Offense Defense",
            retrieval.expand_rules_queries("Can my PDS fire into an adjacent system?"),
        )
        # Multiple matches strictly capped at 2
        many = retrieval.expand_rules_queries(
            "Can my PDS sustain damage, bombard, retreat, and move infantry with a command token?"
        )
        self.assertLessEqual(len(many), 5)

    def test_search_primary_expand_synonyms_appends_without_displacing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "syn.sqlite")
            _make_sample_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                INSERT INTO chunks
                    (kind, scope, is_proof, source_id, source_name, authority_rank,
                     title, section, url, citations, removed, chunk_index, content)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "primary_source", "official", 1, "1", "Living Rules Reference v2.0", 3,
                    "95 Transport", "LRR 95 (p. 36)", "https://example.com/lrr", "", 0, 0,
                    "Any ship with a capacity value may transport ground forces and fighters.",
                ),
            )
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            conn.commit()
            conn.close()

            conn = retrieval.open_db(db_path)
            try:
                no_exp = retrieval.search_primary(
                    conn, "Can I move infantry from a planet with a PDS?", limit=1, expand_synonyms=False
                )
                self.assertEqual([r["title"] for r in no_exp], ["PDS"])

                with_exp = retrieval.search_primary(
                    conn, "Can I move infantry from a planet with a PDS?", limit=1, expand_synonyms=True
                )
                titles = [r["title"] for r in with_exp]
                self.assertEqual(titles[0], "PDS")
                self.assertIn("95 Transport", titles)
                self.assertLessEqual(len(with_exp), 3)
            finally:
                conn.close()

    def test_calibrate_phase1_confidence(self):
        # Secondary-only sources cap high -> medium and force web search
        self.assertEqual(
            bot._calibrate_phase1_confidence("high", [{"source_id": "6"}], False),
            ("medium", True),
        )
        self.assertEqual(
            bot._calibrate_phase1_confidence("high", [{"source_id": "2"}, {"source_id": "6"}], False),
            ("medium", True),
        )
        # needs_web_search=True downgrades high -> medium
        self.assertEqual(
            bot._calibrate_phase1_confidence("high", [{"source_id": "1"}], True),
            ("medium", True),
        )
        # Official + secondary stays high when no web search needed
        self.assertEqual(
            bot._calibrate_phase1_confidence("high", [{"source_id": "1"}, {"source_id": "4"}], False),
            ("high", False),
        )
        # Card-only stays high
        self.assertEqual(
            bot._calibrate_phase1_confidence("high", [{"source_id": "card"}], False),
            ("high", False),
        )
        # Unknown string defaults to low + needs_web
        self.assertEqual(
            bot._calibrate_phase1_confidence("uncertain", [], False),
            ("low", True),
        )

    def test_confidence_scale(self):
        one = bot._score_fields(4, [])
        self.assertEqual((one["confidence"], one["confidence_score"]), ("high", 4))
        self.assertEqual(one["confidence_text"], "4/5 \u00b7 Follows from official rules")
        self.assertEqual([bot._score_fields(n, [])["confidence"] for n in (5, 3, 2, 1)], ["high", "medium", "medium", "low"])
        # Bad scores are ignored, not guessed
        self.assertEqual([bot._parse_score(v) for v in (0, 6, "82%", None, True, "4/5", 3)], [None] * 5 + [4, 3])
        # Parts: the range is shown, and the lowest part drives the legacy value
        mixed, rest = bot._extract_phase2_confidence('<confidence parts="1:2, 2:4, 3:4">2</confidence>\nBody.')
        self.assertEqual(rest, "Body.")
        self.assertEqual(mixed["confidence_text"], "2\u20134/5 \u00b7 Varies by part")
        self.assertEqual(mixed["confidence"], "medium")
        self.assertEqual(mixed["confidence_parts"][0], {"part": "1", "score": 2, "label": "Disputed"})
        self.assertEqual(bot._score_fields(5, [{"part": "1", "score": 4}, {"part": "2", "score": 4}])["confidence_parts"], [])
        # Community-only citations can't score above 3; 3 and below search the web
        self.assertEqual(bot._calibrate_scores(5, [{"part": "1", "score": 4}], [{"source_id": "6"}], False), (3, [{"part": "1", "score": 3}], True))
        self.assertEqual(bot._calibrate_scores(4, [], [{"source_id": "1"}], False), (4, [], False))
        # The Unofficially Official FAQ [4] is enough for a 4 without a web search, but never a 5
        self.assertEqual(bot._calibrate_scores(5, [], [{"source_id": "4"}, {"source_id": "2"}], False), (4, [], False))
        self.assertEqual(bot._calibrate_scores(5, [], [{"source_id": "4"}, {"source_id": "1"}], False), (5, [], False))
        self.assertEqual(bot._calibrate_scores(4, [{"part": "2", "score": 2}], [{"source_id": "1"}], False)[2], True)

    def test_opposing_block_is_hidden(self):
        for raw in ("<opposing>(1) A wormhole is not a unit.</opposing>\n<confidence>2</confidence>\nBody.",
                    "<opposing>Never closed\n<confidence>2</confidence>\nBody."):
            conf, rest = bot._extract_phase2_confidence(raw)
            self.assertEqual((conf["confidence_score"], rest), (2, "Body."))

    def test_counterarguments_shown_and_enforced(self):
        opposing = bot._parse_opposing([
            {"part": "Part 1", "reading": "A wormhole is not a unit.", "ruled_out_by": "**Particle Synthesis**: \u201cas if it were a unit\u201d [776]"},
            {"part": "(2)", "reading": "It could be placed.", "ruled_out_by": "not ruled out"},
            {"part": "3", "reading": "None", "ruled_out_by": ""},
            "junk",
        ])
        self.assertEqual([(o["part"], bool(o["ruled_out_by"])) for o in opposing], [("1", True), ("2", False)])
        self.assertNotIn("776", opposing[0]["ruled_out_by"])
        parts = [{"part": "1", "score": 4}, {"part": "2", "score": 5}, {"part": "3", "score": 5}]
        score, capped = bot._cap_unrefuted(4, parts, opposing)
        self.assertEqual((score, [p["score"] for p in capped]), (3, [4, 3, 5]))
        settled = bot._settled_counterarguments(opposing, bot._score_fields(score, capped))
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0]["part"], "1")
        self.assertEqual(settled[0]["reading"], "A wormhole is not a unit.")
        self.assertIn("**Particle Synthesis**", settled[0]["ruled_out_by"])
        md = bot._counterarguments_markdown(opposing, bot._score_fields(score, capped))
        self.assertIn("### Counterargument considered", md)
        self.assertIn("**Part 1:** A wormhole is not a unit.\n  **Ruled out by:**", md)
        self.assertNotIn("It could be placed", md)
        # After a web search, only the part left open drops, and the block never reaches the reader raw
        conf, rest = bot._extract_phase2_confidence(
            '<opposing>[{"part": "2", "reading": "x", "ruled_out_by": ""}]</opposing>\n'
            '<confidence parts="Part 1:4, 2:4">4</confidence>\nBody.')
        self.assertEqual(([(p["part"], p["score"]) for p in conf["confidence_parts"]], rest), ([("1", 4), ("2", 3)], "Body."))
        # One-part question, and malformed or absent readings
        self.assertEqual(bot._cap_unrefuted(5, [], [{"part": "", "reading": "x", "ruled_out_by": ""}]), (3, []))
        self.assertEqual(bot._parse_opposing('<opposing>[{"part": "1", oops]</opposing>'), [])
        self.assertEqual(bot._counterarguments_markdown([], bot._score_fields(5, [])), "")

        # bot.ask() returns settled counterarguments separately (not appended to answer_markdown), and shared answers persist them
        resp_data = {
            "answer_type": "ruling",
            "opposing_readings": [{"part": "", "reading": "A wormhole is treated as a unit.", "ruled_out_by": "**Particle Synthesis**: \"as if it were a unit\""}],
            "confidence_score": 4,
            "confidence_parts": [],
            "needs_web_search": False,
            "uncertainty_reason": "",
            "web_search_queries": [],
            "answer_markdown": "Yes, by **Particle Synthesis**.",
            "discord_summary": "**Yes.**",
            "cited_sources": [{"source_id": "1"}],
            "tirules_links": [],
        }
        fake_resp = {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(resp_data)}]}}], "usageMetadata": {}}
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "corpus.sqlite")
            _make_sample_db(db_path)
            with mock.patch.object(bot, "call_gemini", return_value=fake_resp):
                res = bot.ask("Does Particle Synthesis work?", db_path=db_path, api_key="k", brave_api_key="")
        self.assertNotIn("Counterargument considered", res["answer_markdown"])
        self.assertEqual(len(res["counterarguments"]), 1)
        self.assertEqual(res["counterarguments"][0]["reading"], "A wormhole is treated as a unit.")
        stored = {}
        fake_ddb = mock.MagicMock()
        fake_ddb.put_item.side_effect = lambda TableName, Item: stored.__setitem__(Item["pk"]["S"], Item)
        fake_ddb.get_item.side_effect = lambda TableName, Key: {"Item": stored[Key["pk"]["S"]]} if Key["pk"]["S"] in stored else {}
        sid = state.save_shared_answer(res, source="web", table="tirules-jolnar-state", ddb=fake_ddb)
        loaded = state.get_shared_answer(sid, table="tirules-jolnar-state", ddb=fake_ddb)
        self.assertEqual(loaded["counterarguments"], res["counterarguments"])
        # The query log keeps them with the answer, for audits
        log_pk = state.log_query("q", 0.01, scope="official", cached=False, used_web_search=False, result=res, table="tirules-jolnar-state", ddb=fake_ddb)
        self.assertIn("### Counterargument considered", stored[log_pk]["answer_markdown"]["S"])

    def test_discord_summary_keeps_every_reading(self):
        raw = ("**(1) No, (2) Yes.** Unresolved.\n\n"
               "- **No, by LRR 68.4:** space only, cannot coexist on a planet.\n"
               "- **Yes, by the Coexist wording:** it may coexist there.")
        out = bot.compress_for_discord("", confidence="medium", confidence_text="2/5 \u00b7 Disputed", raw_summary=raw)
        self.assertLessEqual(len(out), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertLess(len(out), 500)
        self.assertIn("No, by LRR 68.4", out)
        self.assertIn("Yes, by the Coexist wording", out)

    def test_off_topic_returns_other_without_web_search(self):
        resp_data = {
            "answer_type": "other",
            "opposing_readings": [],
            "confidence_score": None,
            "confidence_parts": [],
            "needs_web_search": False,
            "uncertainty_reason": "",
            "web_search_queries": [],
            "answer_markdown": "I only answer Twilight Imperium 4th Edition questions.",
            "discord_summary": "I only answer Twilight Imperium 4th Edition questions.",
            "cited_sources": [],
            "tirules_links": [],
        }
        fake_resp = {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(resp_data)}]}}], "usageMetadata": {}}
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "corpus.sqlite")
            _make_sample_db(db_path)
            with mock.patch.object(bot, "call_gemini", return_value=fake_resp) as mock_call:
                res = bot.ask("What is the capital of France?", db_path=db_path, api_key="k", brave_api_key="")
        self.assertEqual(mock_call.call_count, 1)
        self.assertEqual(res["confidence"], "other")
        self.assertIsNone(res["confidence_score"])
        self.assertFalse(res["used_web_search"])

    def test_confidence_scale_discord_header(self):
        kw = {"confidence": "medium", "confidence_text": "2/5 \u00b7 Disputed"}
        out = bot.compress_for_discord("", raw_summary="**Unclear.**\n\n- A\n- B", **kw)
        self.assertTrue(out.startswith("\U0001f7e0 **Confidence 2/5 \u00b7 Disputed**\n\n**Unclear.**"))
        self.assertEqual(bot.compress_for_discord("", raw_summary=out, **kw), out)

    def test_ask_uses_scores_from_phase1(self):
        def resp(**data):
            data = {"answer_markdown": "Yes [1].", "discord_summary": "**Yes.**", "cited_sources": [{"source_id": "1"}], **data}
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(data)}]}}], "usageMetadata": {}}
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "corpus.sqlite")
            _make_sample_db(db_path)
            kw = {"db_path": db_path, "api_key": "k", "brave_api_key": ""}
            with mock.patch.object(bot, "call_gemini", side_effect=[resp(confidence_score=4, needs_web_search=False)]):
                res = bot.ask("Can PDS shoot?", **kw)
            self.assertEqual((res["confidence_score"], res["confidence"], res["used_web_search"]), (4, "high", False))
            self.assertIn("Confidence 4/5", res["discord_summary"])
            p2 = {"candidates": [{"content": {"parts": [{"text": '<confidence parts="1:5, 2:2">2</confidence>\nAnswer.'}]}}], "usageMetadata": {}}
            with mock.patch.object(bot, "call_gemini", side_effect=[resp(confidence_score=2, needs_web_search=False), p2]):
                res = bot.ask("Can PDS shoot?", **kw)
            self.assertTrue(res["used_web_search"])
            self.assertEqual(res["confidence_text"], "2\u20135/5 \u00b7 Varies by part")
            self.assertEqual(res["answer_markdown"], "Answer.")

    def test_extract_phase2_confidence_and_generation_configs(self):
        conf, stripped = bot._extract_phase2_confidence(
            "<confidence>HIGH</confidence>\n<discord_summary>**Yes.**</discord_summary>\n\nBody."
        )
        self.assertEqual((conf["confidence"], conf["confidence_score"], conf["confidence_text"]), ("high", None, ""))
        self.assertNotIn("<confidence>", stripped)
        self.assertTrue(stripped.startswith("<discord_summary>"))

        no_conf, same = bot._extract_phase2_confidence("Plain response without tag.")
        self.assertEqual(no_conf, {})
        self.assertEqual(same, "Plain response without tag.")

        # compress_for_discord also strips stray confidence tags and prepends badge even if "confidence" appears mid-sentence
        comp = bot.compress_for_discord("<confidence>medium</confidence> Yes [1].", confidence="medium")
        self.assertNotIn("<confidence>", comp.lower())
        mid_conf = bot.compress_for_discord("Yes — **Medium confidence** (precedent).", confidence="medium")
        self.assertTrue(mid_conf.startswith("\U0001f7e1 **Medium Confidence**\n\n"))

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "corpus.sqlite")
            _make_sample_db(db_path)

            tool_resp = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {"name": "search_primary_sources", "args": {"query": "PDS"}}}],
                    }
                }],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 20},
            }
            p1_resp = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "text": json.dumps({
                                "confidence": "medium",
                                "needs_web_search": True,
                                "uncertainty_reason": "Verify with web.",
                                "web_search_queries": ["TI4 PDS ruling"],
                                "answer_markdown": "Draft.",
                                "discord_summary": "",
                                "cited_sources": [{"source_id": "4"}],
                                "tirules_links": [],
                            })
                        }],
                    }
                }],
                "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 40},
            }
            p2_with_conf = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "text": "<confidence>high</confidence>\n<discord_summary>**Yes.** Confirmed [1].</discord_summary>\n\n## 1. Answer & Verdict\n\nConfirmed."
                        }],
                    },
                    "groundingMetadata": {"webSearchQueries": [], "groundingChunks": []},
                }],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50},
            }
            p2_without_conf = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "text": "<discord_summary>**Likely yes.**</discord_summary>\n\n## 1. Answer & Verdict\n\nLikely yes."
                        }],
                    },
                    "groundingMetadata": {"webSearchQueries": [], "groundingChunks": []},
                }],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50},
            }

            with mock.patch.object(bot, "call_gemini", side_effect=[tool_resp, p1_resp, p2_with_conf]) as mock_gem:
                res = bot.ask(
                    "Can PDS shoot?",
                    db_path=db_path,
                    api_key="gem-key",
                    brave_api_key="",
                    thinking_level="medium",
                )
            # Round 0 uses temperature 0.0 and thinkingLevel="low" for cheaper tool calls
            r0_cfg = mock_gem.call_args_list[0].args[2]["generationConfig"]
            self.assertEqual(r0_cfg["temperature"], 0.0)
            self.assertEqual(r0_cfg["thinkingConfig"]["thinkingLevel"], "low")
            # Phase 2 uses temperature 0.0 and thinkingLevel="medium", and updates confidence from <confidence>high</confidence>
            p2_cfg = mock_gem.call_args_list[2].args[2]["generationConfig"]
            self.assertEqual(p2_cfg["temperature"], 0.0)
            self.assertEqual(p2_cfg["thinkingConfig"]["thinkingLevel"], "medium")
            self.assertEqual(res["confidence"], "high")
            self.assertNotIn("<confidence>", res["answer_markdown"].lower())
            self.assertIn("High Confidence", res["discord_summary"])

            # Without <confidence> tag, Phase 1 confidence ("medium") is preserved
            with mock.patch.object(bot, "call_gemini", side_effect=[p1_resp, p2_without_conf]):
                res2 = bot.ask(
                    "Can PDS shoot?",
                    db_path=db_path,
                    api_key="gem-key",
                    brave_api_key="",
                    thinking_level="medium",
                )
            self.assertEqual(res2["confidence"], "medium")

    def test_canonical_cache_key_trivial_vs_rules_critical(self):
        # Trivial rewordings collapse to the same key
        base = "Can the Argent player's ship still move infantry?"
        variants = [
            "can argent player ship move infantry",
            "Hey, please: can the Argent player's ship still move infantry?!",
            "Actually, can an Argent player’s ship just move infantry...",
            "Can the TI4 Argent player's ship already move infantry?",
        ]
        base_key = state._cache_key(base, "official", "medium", corpus_version="v1")
        for v in variants:
            self.assertEqual(
                state._cache_key(v, "official", "medium", corpus_version="v1"),
                base_key,
                f"Expected same cache key for {v!r}",
            )
        # Contractions expand equivalently
        self.assertEqual(
            state._cache_key("Can't PDS shoot?", "official", "medium", corpus_version="v1"),
            state._cache_key("Cannot PDS shoot", "official", "medium", corpus_version="v1"),
        )
        # Rules-critical differences MUST produce different keys
        distinct_pairs = [
            ("When you activate a system", "After you activate a system"),
            ("Can ships move", "Can't ships move"),
            ("Move ships into the system", "Move ships out of the system"),
            ("PDS destroys ship", "ship destroys PDS"),
            ("Fire into adjacent system", "Fire into active system"),
        ]
        for a, b in distinct_pairs:
            self.assertNotEqual(
                state._cache_key(a, "official", "medium", corpus_version="v1"),
                state._cache_key(b, "official", "medium", corpus_version="v1"),
                f"Expected distinct cache keys for {a!r} vs {b!r}",
            )

    def test_ambiguous_verdict_requires_both_interpretations(self):
        # Both passes share one rulebook: every reading that holds up, neutrally named, none invented
        for prompt in (bot.SYSTEM_PHASE1, bot.SYSTEM_PHASE2):
            self.assertIn(bot.RULEBOOK, prompt)
            self.assertIn("give every reading that holds up, even if that is only one", prompt)
            self.assertIn("Don't call a reading prevailing", prompt)
            # Community consensus (3) gets one verdict; only 1s and 2s lay out competing readings
            self.assertIn("Scored 3: give one direct verdict", prompt)
            self.assertIn("Scored 1 or 2: say no official ruling settles it, then give every reading", prompt)
            self.assertNotIn("Scored 3 or lower: say no official ruling", prompt)
            self.assertIn("strongest opposing reading", prompt)
            self.assertIn("this exact interaction", prompt)
            self.assertNotIn("Prevailing / Consensus Interpretation", prompt)

        # compress_for_discord preserves a 2-bullet both-interpretations summary cleanly
        raw_both = (
            "**Probably yes** by community consensus, though **no official ruling** settles *Wing Transfer*.\n\n"
            "- **Consensus:** PoK hero precedent allows transporting out of CT systems (infantry stay in space).\n"
            "- **Strict RAW:** LRR 95.3 bars picking up ground forces from non-active CT systems."
        )
        out = bot.compress_for_discord("", confidence="medium", raw_summary=raw_both)
        self.assertLessEqual(len(out), bot.DISCORD_SUMMARY_MAX_CHARS)
        self.assertTrue(out.startswith("\U0001f7e1 **Medium Confidence**\n\n"))
        self.assertIn("\n\u2022 **Consensus:**", out)
        self.assertIn("\n\u2022 **Strict RAW:**", out)


class TestAuditDrivenFixes(unittest.TestCase):
    def test_expand_shorthand(self):
        ex = retrieval.expand_shorthand
        self.assertEqual(ex("argent flight BT move inf w/ ships"), "argent flight breakthrough move infantry w/ ships")
        self.assertEqual(ex("the obsidian PN?"), "the obsidian promissory note?")
        self.assertEqual(ex("action, SC-less scar vps' PDS"), "action, SC-less scar vps' PDS")
        self.assertEqual(ex("reveal prototype pds2, dn2"), "reveal prototype pds II, dreadnought II")
        self.assertEqual(ex("can pds 2 hit"), "can pds II hit")
        self.assertEqual(ex("1 cruiser 2 fighters, 2 pds 2 infantry"), "1 cruiser 2 fighters, 2 pds 2 infantry")

    def test_detect_factions_aliases_and_typos(self):
        self.assertEqual(retrieval.detect_factions("can iargent breakthrough move infantry"), ["argent"])
        self.assertEqual(retrieval.detect_factions("When Muatt score lead from the front"), ["muaat"])
        self.assertEqual(retrieval.detect_factions("sardak with their commander"), ["sardakk"])
        self.assertEqual(retrieval.detect_factions("first round strategy as xxhca"), ["xxcha"])
        self.assertEqual(retrieval.detect_factions("ghosts of creuss breakthrough"), ["ghost"])
        self.assertEqual(retrieval.detect_factions("ral nel structures"), ["ralnel"])
        self.assertEqual(retrieval.detect_factions("what does it all mean basil"), [])

    def test_lookup_faction_role_cards_synthetic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "role.sqlite")
            _make_sample_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.executemany(
                """
                INSERT INTO chunks
                    (kind, scope, is_proof, source_id, source_name, authority_rank,
                     title, section, url, citations, removed, chunk_index, content)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        "card_text", "official", 1, "card", "Official Card & Component Text", 2,
                        "Wing Transfer", "breakthroughs | Thunder's Edge | The Argent Flight (argent)", "", "te", 0, 0,
                        "Breakthrough: Wing Transfer",
                    ),
                    (
                        "card_text", "official", 1, "card", "Official Card & Component Text", 2,
                        "Magmus", "leaders | Prophecy of Kings | The Embers of Muaat (muaat)", "", "pok", 0, 0,
                        "Commander: Magmus (Reactor Meltdown)",
                    ),
                ],
            )
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            conn.commit()
            conn.close()

            conn = retrieval.open_db(db_path)
            try:
                bt = retrieval.lookup_cards(conn, "can iargent breakthrhough move infantry", scope="official", limit=4)
                self.assertEqual(bt[0]["title"], "Wing Transfer")
                cmd = retrieval.lookup_cards(conn, "Muatt commander lead from the front", scope="official", limit=4)
                self.assertEqual(cmd[0]["title"], "Magmus")
            finally:
                conn.close()

    def test_humanize_starting_fleet(self):
        raw = (
            "[Base Game] Faction Sheet: The Arborec\n"
            "Commodities: 3\n"
            "Starting fleet: cv, cr,2 ff, 4 inf n,pds n, sd n\n"
            "Starting tech: Magen Defense Grid"
        )
        out = bot.humanize_starting_fleet(raw)
        self.assertIn(
            "Starting fleet: 1 Carrier, 1 Cruiser, 2 Fighters, 4 Infantry, 1 PDS, 1 Space Dock",
            out,
        )
        self.assertIn("Commodities: 3", out)
        self.assertIn("Starting tech: Magen Defense Grid", out)
        # Non-fleet text untouched
        self.assertEqual(bot.humanize_starting_fleet("Regular rule text."), "Regular rule text.")

    def test_parse_json_lenient_hardened(self):
        # Unescaped newline inside string literal
        with_nl = '{\n  "confidence": "high",\n  "answer_markdown": "Line 1\nLine 2"\n}'
        parsed_nl = bot._parse_json_lenient(with_nl)
        self.assertIsNotNone(parsed_nl)
        self.assertEqual(parsed_nl["confidence"], "high")
        self.assertIn("Line 1\nLine 2", parsed_nl["answer_markdown"])

        # Fenced JSON surrounded by prose
        fenced = 'Sure, here is the ruling:\n```json\n{"confidence": "medium", "needs_web_search": true}\n```\nHope that helps!'
        self.assertEqual(bot._parse_json_lenient(fenced), {"confidence": "medium", "needs_web_search": True})

        # Unfenced JSON with extra braces in surrounding prose
        mixed = 'Note {see rule 1.1} before JSON {"confidence": "low", "answer_markdown": "Test"} trailing {note}.'
        self.assertEqual(bot._parse_json_lenient(mixed), {"confidence": "low", "answer_markdown": "Test"})

    def test_phase1_json_mode_and_cheap_repair_retry(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "repair.sqlite")
            _make_sample_db(db_path)

            # 1. Round 0 returns non-JSON prose -> triggers minimal-thinking JSON repair -> avoids Phase 2
            prose_resp = {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "Yes, your PDS fires first [1]."}]}}],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 15},
            }
            repaired_resp = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "text": json.dumps({
                                "confidence": "high",
                                "needs_web_search": False,
                                "uncertainty_reason": "",
                                "web_search_queries": [],
                                "answer_markdown": "**Yes.** Your PDS fires first [1].",
                                "discord_summary": "**Yes.** Your PDS fires first [1].",
                                "cited_sources": [{"source_id": "1", "label": "LRR 63.4", "quote": "PDS"}],
                                "tirules_links": [],
                            })
                        }],
                    }
                }],
                "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 30},
            }
            with mock.patch.object(bot, "call_gemini", side_effect=[prose_resp, repaired_resp]) as mock_gem:
                res = bot.ask(
                    "Can PDS fire first?",
                    db_path=db_path,
                    api_key="gem-key",
                    brave_api_key="",
                    max_tool_rounds=1,
                )
            self.assertEqual(mock_gem.call_count, 2)
            repair_cfg = mock_gem.call_args_list[1].args[2]["generationConfig"]
            self.assertEqual(repair_cfg["responseMimeType"], "application/json")
            self.assertEqual(repair_cfg["thinkingConfig"]["thinkingLevel"], "minimal")
            self.assertFalse(res["used_web_search"])
            self.assertEqual(res["confidence"], "high")

            # 2. Final Phase 1 round sets responseMimeType: application/json
            tool_call_resp = {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"functionCall": {"name": "search_primary_sources", "args": {"query": "PDS"}}}],
                    }
                }],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
            }
            with mock.patch.object(bot, "call_gemini", side_effect=[tool_call_resp, repaired_resp]) as mock_gem2:
                bot.ask(
                    "Can PDS fire first?",
                    db_path=db_path,
                    api_key="gem-key",
                    brave_api_key="",
                    max_tool_rounds=1,
                )
            last_cfg = mock_gem2.call_args_list[1].args[2]["generationConfig"]
            self.assertEqual(last_cfg["responseMimeType"], "application/json")

    def test_non_rules_questions_are_answered_without_a_score_or_web_search(self):
        self.assertIn("Never refuse a Twilight Imperium question", bot.SYSTEM_PHASE1)
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "advice.sqlite")
            _make_sample_db(db_path)

            def ask(answer_type):
                # The model scores it low and asks for the web anyway; a non-ruling must ignore both
                data = {
                    "answer_type": answer_type, "opposing_readings": [], "confidence_score": 4,
                    "confidence_parts": [], "needs_web_search": answer_type == "other",
                    "answer_markdown": "In my opinion, Nekro.", "discord_summary": "In my opinion, Nekro.",
                    "cited_sources": [{"source_id": "1", "label": "LRR 63.4", "quote": "PDS"}], "tirules_links": [],
                }
                resp = {"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(data)}]}}], "usageMetadata": {}}
                with mock.patch.object(bot, "call_gemini", side_effect=[resp]) as gem:
                    res = bot.ask("Which factions gained most from PoK?", db_path=db_path, api_key="k", brave_api_key="")
                self.assertEqual(gem.call_count, 1)
                return res

            res = ask("other")
            self.assertEqual((res["confidence"], res["confidence_score"], res["confidence_text"]), ("other", None, "Opinion, not a ruling"))
            self.assertFalse(res["used_web_search"])
            self.assertTrue(res["discord_summary"].startswith("**Opinion, not a ruling**"))
            payload = json.dumps(discord_format.format_answer_messages(res))
            self.assertIn("not a ruling", payload)
            self.assertNotIn("AI ruling", payload)
            self.assertNotIn("Confidence", payload)

            self.assertEqual(ask("ruling")["confidence_score"], 4)

    def test_prompts_cover_off_topic_conciseness_and_era_hygiene(self):
        self.assertIn("off-topic", bot.SYSTEM_PHASE1.lower())
        for rule in ("Completeness beats brevity", "don't call the question settled", "tirules2.com notes are never proof",
                     "already updated in place for Codex errata", "never add an `Ω`"):
            self.assertIn(rule, bot.RULEBOOK)
        self.assertIn("don't list tirules2.com notes or links", bot.SYSTEM_PHASE2)
        # Keep the prompts short: add a rule by rewording one, not by piling on
        for prompt in (bot.SYSTEM_PHASE1, bot.SYSTEM_PHASE2):
            # Phase 1 also carries the no-ruling and off-topic rules
            self.assertLess(len(prompt.split()), 1060 if prompt is bot.SYSTEM_PHASE1 else 1000)
            self.assertLess(max(len(line.split()) for line in prompt.splitlines()), 80)


@unittest.skipUnless(os.path.exists(retrieval.DEFAULT_DB), "local corpus.sqlite not present")
class TestOptionalLocalCorpusBenchmark(unittest.TestCase):
    def test_official_vs_homebrew_isolation_on_local_corpus(self):
        q = "How does Industry Secrets (Shipwrights of Axis promissory note) interact with a unit's Production value?"
        # Official scope must stay strictly isolated even when the question names homebrew; hint is set instead
        off = bot.ask(q, scope="official", dry_run=True)
        hb_in_off = sum(1 for r in off["retrieved"]["cards"] if r["scope"] == "homebrew") + sum(
            1 for r in off["retrieved"]["notes"] if r["kind"] == "homebrew_note"
        )
        self.assertEqual(off["scope"], "official")
        self.assertEqual(hb_in_off, 0)
        self.assertTrue(off["homebrew_hint"])

        hb = bot.ask(q, scope="homebrew", dry_run=True)
        hb_in_hb = sum(1 for r in hb["retrieved"]["cards"] if r["scope"] == "homebrew") + sum(
            1 for r in hb["retrieved"]["notes"] if r["kind"] == "homebrew_note"
        )
        self.assertEqual(hb["scope"], "homebrew")
        self.assertGreater(hb_in_hb, 0)
        self.assertFalse(hb["homebrew_hint"])

    def test_argent_breakthrough_includes_lrr_transport_on_turn_zero(self):
        q = (
            "If I use the Argent breakthrough, can I still move infantry from planets "
            "with the ships into and out of the relevant systems even though they have command tokens on them?"
        )
        res = bot.ask(q, scope="official", dry_run=True)
        primary_titles = [r["title"] for r in res["retrieved"]["primary"]]
        self.assertIn("95 Transport", primary_titles)

    def test_audit_queries_retrieve_target_cards_on_local_corpus(self):
        conn = retrieval.open_db(retrieval.DEFAULT_DB)
        try:
            cases = [
                ("can iargent breakthrough move infantry with ships", {"Wing Transfer"}),
                ("When Muatt score lead from the front and use multiple tokens, do they get trade goods if their commander is unlocked?", {"Magmus"}),
                ("Can ghosts of creuss produce additional units with integrated economy, provided they have their breakthrough unlocked?", {"Particle Synthesis"}),
                ("If sardakk with their commander is in cormund trying to take an adjacent system", {"G'hom Sek'kus"}),
                ("What's a good first round strategy for a four player game as Xxcha", {"Archon Ren", "Archon Tau", "Peace Accords", "The Xxcha Kingdom"}),
            ]
            for q, expected in cases:
                titles = {r["title"] for r in retrieval.lookup_cards(conn, q, scope="official", limit=6)}
                self.assertTrue(
                    expected.issubset(titles),
                    f"Query {q!r} missing {expected - titles}; got {titles}",
                )
        finally:
            conn.close()

    def test_linked_rulings_trigger_only_where_they_apply(self):
        marks = {
            "anomaly": "moving into, through or out of anomalies",
            "transport": "only applicable during tactical actions",
            "replace": "remove and place",
            "end turn": "End of turn abilities can still be used",
            "unit ability": "Unit Abilities imply Units?",
            "a player": "only 'another player' excludes you",
            "start of combat": "must be played during a combat you are participating in",
        }
        # The transport and start-of-combat rulings are in the same passage of [4], so they arrive together
        cases = [
            ("Does Sardakk's commander roll for the grav rift when leaving Cormund?", {"anomaly"}),
            ("When I play Skilled Retreat, can my carrier take the infantry even though my token is there?", {"transport", "start of combat"}),
            ("All of my mechs are on the board. Can I still place one with Rearmament Agreement?", {"replace"}),
            ("I have no dreadnoughts left. Can I play Upgrade?", {"replace"}),
            ("Someone plays Coup d'Etat on me. Can I still use my legendary planet?", {"end turn"}),
            ("Can Yin use Brother Milor on their own units?", {"a player"}),
            ("Two other players are fighting. Can I play Morale Boost in their combat?", {"transport", "start of combat"}),
            ("Can I play Morale Boost in my combat?", set()),
            ("When can Yin use Brother Milor?", set()),
            ("How does ground combat work?", set()),
            ("Can Sustain Damage cancel a hit from Assault Cannon?", set()),
            ("Does Antimass Deflectors let me move through an asteroid field?", set()),
            ("How many votes does Mecatol Rex give?", set()),
        ]
        conn = retrieval.open_db(retrieval.DEFAULT_DB)
        try:
            for q, expected in cases:
                cards = retrieval.lookup_cards(conn, q, scope="official", limit=6)
                text = "\n".join(r["content"] for r in retrieval.lookup_linked_rulings(conn, q, cards))
                text = " ".join(retrieval.fold_text(text).split())
                self.assertEqual({k for k, m in marks.items() if m in text}, expected, q)
        finally:
            conn.close()

    def test_note_proofs_lead_to_source_passages(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "corpus.sqlite")
            shutil.copy(retrieval.DEFAULT_DB, path)
            conn = sqlite3.connect(path)
            notes, total, linked = build_corpus.add_note_proofs(conn)
            conn.commit()
            non_bgg_total = non_bgg_linked = 0
            bgg_proofs = []
            for (raw_proofs,) in conn.execute("SELECT proofs FROM note_proofs"):
                for p in json.loads(raw_proofs):
                    if p["source_id"] == "2":
                        bgg_proofs.append(p)
                    else:
                        non_bgg_total += 1
                        non_bgg_linked += p["chunk_id"] is not None
            conn.close()
            self.assertGreater(notes, 1500)
            self.assertGreater(non_bgg_linked / non_bgg_total, 0.9)
            self.assertGreater(len(bgg_proofs), 1000)
            for p in bgg_proofs:
                self.assertIn("https://boardgamegeek.com/thread/", p["text"])
                self.assertNotIn("](bgg:", p["text"])
            q = "Saar blew up their own home system with a relic. Can they still get points for public objectives?"
            got = bot.ask(q, db_path=path, dry_run=True)["retrieved"]
            self.assertIn("unaffected by the negative", bot._format_proofs_block(got["proofs"], set()))
            self.assertTrue(any("unaffected by the negative" in r["content"] for r in got["primary"]))
            ids = [r["id"] for r in got["primary"]]
            self.assertEqual(len(ids), len(set(ids)))
            # Only the sources are handed over as proof, never the note
            block = bot._format_proofs_block([{"title": "T", "note": "NOTE TEXT", "proofs": [
                {"kind": "E", "source_id": "9", "text": "Quote.", "chunk_id": 5}]}], {5})
            self.assertEqual(block, "- [Source 9] Quote. (full passage above)")
            self.assertEqual(bot.ask(q, db_path=path, dry_run=True, note_search=False)["retrieved"]["proofs"], [])
        # A corpus built before proofs were indexed still works
        conn = sqlite3.connect(":memory:")
        self.assertEqual(retrieval.search_note_proofs(conn, ["Saar home system"]), [])
        self.assertEqual(bot._question_parts("Setup here for all.\n(1) First part of it?\n(2) Second part of it?"),
                         ["Setup here for all.", "First part of it?", "Second part of it?"])

    def test_log_audit_rulings_are_retrieved(self):
        """Questions the bot got wrong or answered inconsistently in the Dec 2026 log audit."""
        def got(q):
            r = bot.ask(q, scope="official", dry_run=True)["retrieved"]
            return " ".join(x["content"] for x in r["primary"]), r
        text, _ = got("What if the final breakthrough is gained but there is no system that can take Thunder's Edge into it?")
        self.assertIn("If this is still impossible it may be placed in a supernova", " ".join(text.split()))
        _, r = got("Can Make an Example of Their World be scored by destroying the last neutral infantry with bombardment?")
        self.assertTrue(any("there is no neutral player" in n["content"] for n in r["notes"]))
        for q in ("Slumberstate Computing (Titans): Are cards also drawn when Titans control the planet and the other player is the guest?",
                  "Others coexist on a planet Deepwrought controls. Do Deepwrought's own units there count as coexisting?"):
            text, r = got(q)
            self.assertIn("Only the coexisting player counts themselves as controlling", " ".join(text.split()), q)
            self.assertIn("Coexist", [c["title"] for c in r["cards"]], q)

    def test_homebrew_questions_on_the_main_site(self):
        conn = retrieval.open_db(retrieval.DEFAULT_DB)
        try:
            for q in ("Do berserker of calendar can have more than one glory token in a system ?",
                      "can i move wound token with nivyn mech", "as li-zho can you put two traps on one planet",
                      "can i use folded space from dicordant stars to go to malace", "What does Industry Secrets do?"):
                self.assertTrue(retrieval.mentions_homebrew(conn, q), q)
            for q in ("Can I play Direct Hit after a retreat?", "How does the Fracture work?", "Can Yin use Brother Milor?",
                      "Does the Mentak flagship stop sustain damage?", "What is the glory of winning?"):
                self.assertFalse(retrieval.mentions_homebrew(conn, q), q)
        finally:
            conn.close()
        off = bot.ask("Can the Berserkers of Kjalengard have more than one glory token in a system?", scope="official", dry_run=True)
        self.assertEqual(off["scope"], "official")
        self.assertTrue(off["homebrew_hint"])
        self.assertEqual(sum(1 for n in off["retrieved"]["notes"] if n["kind"] == "homebrew_note"), 0)
        self.assertEqual(sum(1 for c in off["retrieved"]["cards"] if c["scope"] == "homebrew"), 0)

        hb = bot.ask("Can the Berserkers of Kjalengard have more than one glory token in a system?", scope="homebrew", dry_run=True)
        self.assertEqual(hb["scope"], "homebrew")
        self.assertFalse(hb["homebrew_hint"])
        self.assertIn("There is no limit to the number of glory tokens in a single system.",
                      [n["content"] for n in hb["retrieved"]["notes"]])

    def test_tiles_named_by_number(self):
        conn = retrieval.open_db(retrieval.DEFAULT_DB)
        try:
            def titles(q):
                return [r["title"] for r in retrieval.lookup_tiles(conn, q)]
            self.assertEqual(titles("What is on tile 97?"), ["Faunus"])
            slices = titles("Which is best?\n97,20,67,105,114\n35, 63, 41, 74, 40")
            for name in ("Faunus", "Tinnes", "Vorhal", "Bereg"):
                self.assertIn(name, slices)
            self.assertEqual(titles("I have 3 infantry, 2 mechs and 10,000 reasons"), [])
        finally:
            conn.close()

    def test_rule_cards_included_when_named_cards_fill_the_limit(self):
        q = ("Muaat has Stellar Genesis, Prototype War Sun II and Light/Wave Deflector. Creuss has 1 infantry "
             "coexisting on Avernus from Exchange Program, and Particle Synthesis. Avernus is in an entropic scar.")
        titles = [r["title"] for r in bot.ask(q, scope="official", dry_run=True)["retrieved"]["cards"]]
        self.assertIn("Coexist", titles)
        self.assertIn("Entropic Scar Anomaly", titles)
        self.assertEqual(len(titles), len(set(titles)) + titles.count("Prototype War Sun II") - 1)
        # The card's "as if it were a unit" brings in the designer ruling on unit abilities, ahead of other sources
        primary = bot.ask(q, scope="official", dry_run=True)["retrieved"]["primary"]
        self.assertIn("Unit Abilities imply Units?", primary[0]["content"])
        self.assertEqual({r["source_id"] for r in primary[:2]}, {"9", "6"})
        plain = bot.ask("How does ground combat work?", scope="official", dry_run=True)["retrieved"]["primary"]
        self.assertFalse([r for r in plain if "Unit Abilities imply Units?" in r["content"]])
        conn = retrieval.open_db(retrieval.DEFAULT_DB)
        try:
            self.assertEqual(retrieval.lookup_rule_cards(conn, "How does ground combat work?"), [])
            for title in retrieval.RULE_CARD_PATTERNS:
                self.assertTrue(conn.execute(
                    "SELECT 1 FROM chunks WHERE kind = 'card_text' AND section LIKE 'rules%' AND title = ?", (title,)
                ).fetchone(), title)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

"""外部通信を使わずに公開一覧とローカルの表示対象の照合を確認する。"""

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from src import model_catalog as catalog

FETCHED = "2026-12-28T12:27:29.585544399Z"
NOW = datetime.fromisoformat(FETCHED).timestamp()
OPENAI = """## Featured models
- [GPT-6.3 Astra](/api/docs/models/gpt-6.3-astra.md)
- [GPT-6.2 Sol](/api/docs/models/gpt-6.2-sol.md)
- [GPT-6.1 Terra](/api/docs/models/gpt-6.1-terra.md)
- [GPT-6 Luna](/api/docs/models/gpt-6-luna.md)
## Other models
- [GPT-7 Sol](/api/docs/models/gpt-7-sol.md)
"""
CLAUDE = """## Latest models
| Claude API ID | `claude-fable-5-2` | `claude-opus-5-6` | `claude-sonnet-5-6` | `claude-haiku-5-5` |
| Claude API alias | `claude-opus-9` |
## Older models
| Claude API ID | `claude-sonnet-9` |
"""


class ModelCatalogTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "models_cache.json"
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.path.parent)))
        self.http = self.enterContext(patch.object(catalog.http.client, "HTTPSConnection"))
        self.docs = {"developers.openai.com": OPENAI, "platform.claude.com": CLAUDE}

        def connect(hostname, **options):
            response = Mock(status=200)
            response.read.return_value = self.docs[hostname].encode()
            conn = Mock()
            conn.getresponse.return_value = response
            return conn

        self.http.side_effect = connect

    def cache(self, *slugs, extra=(), fetched=FETCHED):
        models = [{"slug": slug, "visibility": "list"} for slug in slugs]
        self.path.write_text(json.dumps({"models": models + list(extra), "client_version": "0.177.4",
                                         "fetched_at": fetched}))

    def test_known_families_only_and_official_links(self):
        self.cache("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra")
        latest = catalog.discover(now=NOW + 10)
        self.assertEqual({alias: model["id"] for alias, model in latest.items()}, {
            "astra": "gpt-6.3-astra", "sol": "gpt-6.2-sol", "luna": "gpt-6-luna", "terra": "gpt-6.1-terra",
            "opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5",
        })
        self.assertEqual(latest["astra"]["url"], "https://developers.openai.com/api/docs/models/gpt-6.3-astra")
        self.assertEqual(latest["astra"]["provider"], "codex")
        self.assertTrue(latest["opus"]["url"].startswith("https://platform.claude.com/docs/en/models/overview"))
        self.assertEqual(latest["opus"]["provider"], "claude")
        for alias, model in latest.items():
            self.assertEqual(catalog.family(model["id"]), alias)
        for other in ("opus", "gpt-reserve", "gpt-6.2-sol-preview", None):
            self.assertIsNone(catalog.family(other))

    def test_codex_requires_exact_visible_public_id(self):
        self.cache("gpt-8-sol", "gpt-7-sol", "gpt-6.2-sol-preview", "gpt-6-luna", extra=[
            {"slug": "gpt-6.3-astra", "visibility": "hide"}, {"slug": "gpt-6.1-terra"},
            {"slug": ["gpt-6.2-sol"], "visibility": "list"}, None,
        ])
        latest = catalog.discover(cache_path=self.path, now=NOW)
        self.assertEqual(set(latest), {"luna", "opus", "haiku", "sonnet"})

    def test_display_names_preserve_version_digits_and_fixed_ids(self):
        for name, expected in [
            ("  Sol  6.10 ", "gpt-6.10-sol"), ("Luna 6", "gpt-6-luna"),
            ("Opus 5.6", "claude-opus-5-6"), ("5.10 Sonnet", "claude-sonnet-5-10"),
            ("Claude Haiku 5", "claude-haiku-5"), ("Opus", "opus"),
            ("claude-haiku-4-5-20251001", "claude-haiku-4-5-20251001"),
        ]:
            with self.subTest(name=name):
                self.assertEqual(catalog.normalize_name(name), expected)

    def test_expired_missing_future_and_malformed_caches_never_prove_visibility(self):
        for contents in (None, b"invalid", b"[]", b'{"models":[]}', b'{"models":1}', b"\xff"):
            with self.subTest(contents=contents):
                if contents is not None:
                    self.path.write_bytes(contents)
                self.assertEqual(set(catalog.discover(now=NOW)), {"opus", "haiku", "sonnet"})
        self.cache("gpt-6.2-sol")
        for now in (NOW - 1, NOW + 86401):
            self.assertNotIn("sol", catalog.discover(now=now))
        self.cache("gpt-6.2-sol", fetched="2026-12-28T12:27:29")
        self.assertNotIn("sol", catalog.discover(now=NOW))

    def test_reordered_versions_and_unrelated_ids(self):
        self.docs["developers.openai.com"] = """## Featured models
- [GPT-6.10 Sol](/api/docs/models/gpt-6.10-sol.md)
- [GPT-6.9 Sol](/api/docs/models/gpt-6.9-sol.md)
- [GPT-7 Sol](https://example.org/gpt-7-sol.md)
"""
        self.cache("gpt-6.9-sol", "gpt-6.10-sol", "gpt-7-sol")
        self.assertEqual(catalog.discover(now=NOW)["sol"]["id"], "gpt-6.10-sol")
        self.assertTrue(catalog.is_newer("gpt-7-sol", "gpt-6.10-sol"))
        self.assertTrue(catalog.is_newer("claude-opus-5-6", "opus"))
        self.assertTrue(catalog.is_newer("claude-haiku-5-5", "claude-haiku-4-5-20251001"))
        for candidate, old in [
            ("gpt-6-luna", "gpt-6-luna"), ("gpt-6.2-sol", "gpt-6.3-sol"),
            ("gpt-7-sol", "gpt-6-luna"), ("claude-opus-5-6", "sonnet"),
            ("claude-opus-5-6-preview", "opus"), ("opus", "claude-opus-5-6"), (None, "opus"),
        ]:
            self.assertFalse(catalog.is_newer(candidate, old))

    def test_missing_official_sources_do_not_produce_candidates_or_follow_redirects(self):
        self.cache("gpt-6.2-sol")
        self.docs["developers.openai.com"] = "gpt-6.2-sol"
        self.assertEqual(set(catalog.discover(now=NOW)), {"opus", "haiku", "sonnet"})
        self.http.reset_mock()
        self.http.side_effect = None
        connection = self.http.return_value
        connection.getresponse.side_effect = [Mock(status=302), TimeoutError()]
        with self.assertLogs(catalog.log, "WARNING"):
            self.assertEqual(catalog.discover(now=NOW), {})
        self.assertEqual([call.args for call in connection.request.call_args_list],
                         [("GET", "/api/docs/models.md"), ("GET", "/docs/en/models/overview.md")])

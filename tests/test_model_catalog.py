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

    def cache(self, *slugs, extra=()):
        models = [{"slug": slug, "visibility": "list"} for slug in slugs]
        self.path.write_text(json.dumps({"models": models + list(extra), "fetched_at": FETCHED}))

    def test_only_current_official_models_and_visible_codex_ids_are_offered(self):
        self.assertNotIn("luna", catalog.discover(now=NOW))
        self.cache("gpt-7-sol", "gpt-6.2-sol-preview", "gpt-6-luna", extra=[
            {"slug": "gpt-6.3-astra", "visibility": "hide"}, {"slug": "gpt-6.1-terra"},
        ])
        for now in (NOW - 1, NOW + 86401):
            with self.subTest(cache_age=now - NOW):
                self.assertNotIn("luna", catalog.discover(now=now))
        latest = catalog.discover(now=NOW)
        self.assertEqual({alias: model["id"] for alias, model in latest.items()}, {
            "luna": "gpt-6-luna", "opus": "claude-opus-5-6",
            "haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-6",
        })
        for provider in ("codex", "claude"):
            self.http.reset_mock()
            self.assertEqual(catalog.discover(provider=provider, now=NOW),
                             {k: v for k, v in latest.items() if v["provider"] == provider})
            self.http.assert_called_once()

    def test_missing_official_sources_do_not_produce_candidates_or_follow_redirects(self):
        self.cache("gpt-6.2-sol")
        self.http.side_effect = None
        connection = self.http.return_value
        connection.getresponse.side_effect = [Mock(status=302), TimeoutError()]
        with self.assertLogs(catalog.log, "WARNING"):
            self.assertEqual(catalog.discover(now=NOW), {})
        self.assertEqual(self.http.call_count, 2)

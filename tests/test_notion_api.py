"""外部通信を使わず、Notion に送る宛先、共有範囲、重複防止を確認する。"""

import json
import unittest
from unittest.mock import Mock, patch

from src.notion_api import Notion, NotionError, NotionUnauthorized

SOURCE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
ID = "00000000-0000-4000-8000-000000000003"
URL = "https://www.notion.so/" + ID.replace("-", "")
SCHEMA = {
    "object": "data_source", "id": SOURCE, "title": [{"plain_text": "論文"}],
    "properties": {
        "論文名": {"type": "title"}, "URL": {"type": "url"}, "DOI": {"type": "rich_text"},
        "日付": {"type": "date"}, "確認済み": {"type": "checkbox"}, "年": {"type": "number"},
        "分野": {"type": "select", "select": {"options": [{"name": "情報検索", "id": "a"}]}},
        "タグ": {"type": "multi_select", "multi_select": {"options": [{"name": "比較", "id": "b"}]}},
        "人": {"type": "people"},
    },
}
PAGE = {
    "object": "page", "id": ID, "url": "https://untrusted.invalid/",
    "parent": {"type": "data_source_id", "data_source_id": SOURCE},
    "properties": {"論文名": {"type": "title", "title": [{"plain_text": "定例会議"}]},
                   "分野": {"type": "select", "select": {"name": "情報検索"}},
                   "人": {"type": "people", "people": []}},
}
MARKDOWN = {"object": "page_markdown", "id": ID, "markdown": "精度と検索時間を記録。"}
EMPTY = {"results": [], "has_more": False, "next_cursor": None}
PARENT = {**PAGE, "id": SOURCE, "parent": {"type": "workspace", "workspace": True}}
CHILD = {**PAGE, "parent": {"type": "page_id", "page_id": SOURCE}}
BLOCK = {"object": "block", "type": "child_page", "id": ID, "parent": CHILD["parent"],
         "child_page": {"title": "研究会"}}


class NotionTest(unittest.TestCase):
    def setUp(self):
        self.api = Notion("test-token")
        self.call = self.enterContext(patch.object(self.api, "_request"))

    def test_schema_identifies_the_parent_for_same_title_databases(self):
        api = Notion("dummy")
        data = dict(SCHEMA, parent={"type": "database_id", "database_id": ID})
        with patch.object(api, "_request", return_value=data):
            self.assertEqual(api.schema(SOURCE)["database_url"], URL)

    def test_lists_data_sources_without_query_and_propagates_pagination(self):
        self.call.return_value = {"results": [SCHEMA, {**SCHEMA, "in_trash": True}],
                                  "next_cursor": "more", "has_more": True}
        data = self.api.sources(cursor="next")
        self.call.assert_called_once_with("POST", "search", {
            "filter": {"property": "object", "value": "data_source"}, "page_size": 25, "start_cursor": "next",
        })
        self.assertEqual(data, {"items": [{"id": SOURCE, "title": "論文"}], "next_cursor": "more", "truncated": True})

    def test_search_targets_by_title_preserves_query_filter_and_cursor(self):
        for search, kind, title, rows in (
            (self.api.sources, "data_source", "論文", [SCHEMA, {**SCHEMA, "in_trash": True}]),
            (self.api.parents, "page", "定例会議", [PARENT, PAGE, {**CHILD, "is_archived": True}]),
        ):
            with self.subTest(kind=kind):
                self.call.reset_mock()
                self.call.return_value = {"results": rows, "next_cursor": "more", "has_more": True}
                data = search("next", query=title)
                self.call.assert_called_once_with("POST", "search", {
                    "filter": {"property": "object", "value": kind}, "query": title,
                    "page_size": 25, "start_cursor": "next",
                })
                self.assertEqual([(p["id"], p["title"]) for p in data["items"]], [(SOURCE, title)])
                self.assertEqual(data["next_cursor"], "more")
                self.assertTrue(data["truncated"])

    def test_invalid_title_query_does_not_fall_back_to_unfiltered_listing(self):
        for search in (self.api.sources, self.api.parents):
            for query in ("", "  ", [], "あ" * 241):
                with self.assertRaises(NotionError):
                    search(query=query)
        self.call.assert_not_called()

    def test_archived_source_cannot_be_discovered_or_written(self):
        archived = {**SCHEMA, "is_archived": True}
        self.call.side_effect = [{**EMPTY, "results": [archived]}, archived]
        self.assertEqual(self.api.sources(query="論文")["items"], [])
        with self.assertRaises(NotionError):
            self.api.create(SOURCE, {"論文名": "例"})
        self.assertEqual(self.call.call_count, 2)

    def test_untitled_source_keeps_its_identity_without_guessing_a_name(self):
        for title in ([], None, [{"plain_text": "  "}]):
            self.call.return_value = {**EMPTY, "results": [{**SCHEMA, "title": title}]}
            self.assertEqual(self.api.sources()["items"], [{"id": SOURCE, "title": f"無題（{SOURCE[:8]}）"}])

    def test_schema_is_limited_to_supported_fields(self):
        self.call.return_value = SCHEMA
        schema = self.api.schema(SOURCE.replace("-", ""))
        self.call.assert_called_once_with("GET", "data_sources/" + SOURCE)
        self.assertEqual(schema["title_property"], "論文名")
        self.assertEqual(schema["options"], {"分野": ["情報検索"], "タグ": ["比較"]})
        self.assertNotIn("人", schema["properties"])

    def test_only_ids_can_enter_request_paths(self):
        for item in ("../pages", "https://www.notion.so/" + ID, ID + "?foo", 0, None, []):
            with self.assertRaises(NotionError):
                self.api.read(SOURCE, item)
            with self.assertRaises(NotionError):
                self.api.search(item, "検索")
        self.call.assert_not_called()

    def test_search_finds_a_body_match_and_exposes_only_the_checked_page_url(self):
        self.call.side_effect = [{"results": [PAGE], "has_more": True, "next_cursor": "next"}, MARKDOWN]
        result = self.api.search(SOURCE, "検索時間", "previous")
        first, second = self.call.call_args_list
        self.assertEqual(first.args[:2], ("POST", f"data_sources/{SOURCE}/query"))
        self.assertEqual(first.args[2]["start_cursor"], "previous")
        self.assertEqual(second.args, ("GET", f"pages/{ID}/markdown"))
        self.assertTrue(result["truncated"])
        self.assertEqual(result["next_cursor"], "next")
        self.assertEqual(result["items"], [{"id": ID, "url": URL, "title": "定例会議", "snippet": MARKDOWN["markdown"]}])

    def test_partial_search_does_not_claim_there_are_no_results(self):
        capped = {**EMPTY, "request_status": {"type": "incomplete"}}
        self.call.side_effect = [capped, {**EMPTY, "results": [PAGE]}, {**MARKDOWN, "truncated": True}]
        for _ in range(2):
            result = self.api.search(SOURCE, "データセット")
            self.assertEqual(result["items"], [])
            self.assertTrue(result["truncated"])

    def test_read_scope_precedes_markdown_and_limits_response(self):
        self.call.side_effect = [PAGE, {**MARKDOWN, "markdown": "あ" * 20000}]
        result = self.api.read(SOURCE, ID)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["text"]), 16000)
        self.assertEqual(result["properties"], {"論文名": "定例会議", "分野": "情報検索"})

    def test_foreign_or_removed_pages_are_never_read_or_changed(self):
        for page in (PAGE | {"parent": {"type": "data_source_id", "data_source_id": OTHER}},
                     PAGE | {"in_trash": True}, PAGE | {"is_archived": True}, PAGE | {"id": OTHER}):
            self.call.reset_mock()
            self.call.side_effect = [page, SCHEMA, page]
            with self.assertRaises(NotionError):
                self.api.read(SOURCE, ID)
            with self.assertRaises(NotionError):
                self.api.update(SOURCE, ID, {"年": 2026})
            self.assertEqual([c.args[0] for c in self.call.call_args_list], ["GET"] * 3)
            self.assertNotIn("/markdown", str(self.call.call_args_list))

    def test_foreign_query_result_cannot_leak_content(self):
        self.call.return_value = {**EMPTY, "results": [PAGE]}
        with self.assertRaises(NotionError):
            self.api.search(OTHER, "検索")
        self.call.assert_called_once()

    def test_create_uses_the_schema_and_existing_option_ids(self):
        self.call.side_effect = [SCHEMA, EMPTY, PAGE]
        props = {"論文名": "実験結果", "年": 2026, "確認済み": False, "日付": "2026-02-10",
                 "分野": "情報検索", "タグ": ["比較"]}
        self.assertEqual(self.api.create(SOURCE, props, body="あ" * 2001), {"id": ID, "url": URL, "created": True})
        _, check, write = self.call.call_args_list
        self.assertEqual(check.args[2]["filter"], {"property": "論文名", "title": {"equals": "実験結果"}})
        self.assertEqual(write.args[:2], ("POST", "pages"))
        payload = write.args[2]
        self.assertEqual(payload["parent"], PAGE["parent"])
        self.assertEqual(payload["properties"]["分野"], {"select": {"id": "a"}})
        self.assertEqual(payload["properties"]["タグ"], {"multi_select": [{"id": "b"}]})
        self.assertEqual(payload["properties"]["日付"], {"date": {"start": "2026-02-10"}})
        self.assertEqual(payload["markdown"], "あ" * 2001)
        self.assertEqual(payload["markdown_version"], "v2")
        self.assertNotIn("children", payload)

    def test_duplicate_doi_or_url_returns_existing_page_without_writing(self):
        for key, value in (("DOI", "10.1234/example"), ("URL", "https://example.invalid/test")):
            self.call.reset_mock()
            self.call.side_effect = [SCHEMA, {**EMPTY, "results": [PAGE]}]
            result = self.api.create(SOURCE, {"論文名": "別名", key: value}, unique_by=key)
            self.assertEqual(result, {"id": ID, "url": URL, "created": False})
            self.assertEqual(self.call.call_count, 2)
            field = SCHEMA["properties"][key]["type"]
            self.assertEqual(self.call.call_args.args[2]["filter"], {"property": key, field: {"equals": value}})

    def test_invalid_writes_fail_before_dedup_or_creation(self):
        for props, key in [({"人": []}, None), ({"分野": "未知"}, None), ({"URL": "file:///tmp/abc"}, None),
                           ({}, "DOI"), ({"年": 2026}, "年"), ({"年": True}, None), ({"DOI": " "}, "DOI")]:
            self.call.reset_mock()
            self.call.return_value = SCHEMA
            with self.assertRaises(NotionError):
                self.api.create(SOURCE, {"論文名": "実験", **props}, unique_by=key)
            self.call.assert_called_once_with("GET", f"data_sources/{SOURCE}")

    def test_no_insert_if_duplicate_check_incomplete(self):
        self.call.side_effect = [SCHEMA, EMPTY | {"request_status": {"type": "incomplete"}}]
        with self.assertRaises(NotionError):
            self.api.create(SOURCE, {"論文名": "実験"})
        self.assertEqual(self.call.call_count, 2)

    def test_update_only_writes_the_requested_properties(self):
        self.call.side_effect = [SCHEMA, PAGE, PAGE]
        result = self.api.update(SOURCE, ID, {"確認済み": True})
        self.assertEqual(result, {"id": ID, "url": URL})
        self.assertEqual(self.call.call_args.args, ("PATCH", f"pages/{ID}", {"properties": {"確認済み": {"checkbox": True}}}))

    def test_regular_page_listing_excludes_data_source_rows(self):
        self.call.return_value = {**EMPTY, "results": [PAGE, PARENT, {**CHILD, "in_trash": True}]}
        result = self.api.parents()
        self.assertEqual(self.call.call_args.args[2]["filter"], {"property": "object", "value": "page"})
        self.assertEqual([p["id"] for p in result["items"]], [SOURCE])
        self.call.return_value = PAGE
        with self.assertRaises(NotionError):
            self.api.parent(ID)

    def test_read_bound_parent_or_its_direct_child_only(self):
        self.call.side_effect = [PARENT, {**MARKDOWN, "id": SOURCE}, PARENT, CHILD, MARKDOWN,
                                 PARENT, PAGE, PARENT, {**CHILD, "parent": {"type": "page_id", "page_id": OTHER}}]
        self.assertEqual(self.api.read_child(SOURCE, SOURCE)["text"], MARKDOWN["markdown"])
        self.assertEqual(self.api.read_child(SOURCE, ID)["url"], URL)
        for _ in range(2):
            with self.assertRaises(NotionError):
                self.api.read_child(SOURCE, ID)
        self.assertEqual(sum(c.args[1].endswith("/markdown") for c in self.call.call_args_list), 2)

    def test_child_search_checks_block_parent_and_encodes_cursor(self):
        self.call.side_effect = [PARENT, {**EMPTY, "results": [{"type": "link_to_page"}, BLOCK]}, MARKDOWN,
                                 PARENT, {**EMPTY, "results": [{**BLOCK, "parent": PAGE["parent"]}]}]
        result = self.api.search_children(SOURCE, "検索時間", "cursor&limit=2")
        self.assertEqual(result["items"][0]["url"], URL)
        self.assertIn("start_cursor=cursor%26limit%3D2", self.call.call_args_list[1].args[1])
        with self.assertRaises(NotionError):
            self.api.search_children(SOURCE, "検索時間")
        self.assertEqual(self.call.call_count, 5)

    def test_new_page_is_created_directly_under_the_selected_parent(self):
        body = "## 比較\n\n- [出典](https://example.invalid/a)\n\n| 検索 | 精度 |\n|---|---|\n| A | 80 |"
        self.call.side_effect = [PARENT, EMPTY, CHILD]
        result = self.api.create_child(SOURCE, "研究会", body)
        self.assertEqual(result, {"id": ID, "url": URL, "created": True})
        method, path, payload = self.call.call_args.args
        self.assertEqual((method, path, payload["parent"]), ("POST", "pages", CHILD["parent"]))
        self.assertEqual(payload["markdown"], body)
        self.assertEqual(payload["properties"]["title"]["title"][0]["text"]["content"], "研究会")

    def test_child_creation_checks_following_pages_and_stops_on_uncertainty(self):
        first = {"results": [], "next_cursor": "next", "has_more": True}
        self.call.side_effect = [PARENT, first, {**EMPTY, "results": [BLOCK]}, PARENT, *([first] * 5)]
        self.assertEqual(self.api.create_child(SOURCE, "研究会"), {"id": ID, "url": URL, "created": False})
        with self.assertRaises(NotionError):
            self.api.create_child(SOURCE, "別件")
        self.assertTrue(all(c.args[0] == "GET" for c in self.call.call_args_list))

    def test_incomplete_child_listing_cannot_authorize_creation(self):
        for cursor in (None, "more"):
            with self.subTest(cursor=cursor):
                self.call.reset_mock()
                partial = {"results": [], "request_status": {"type": "incomplete"},
                           "has_more": bool(cursor), "next_cursor": cursor}
                self.call.side_effect = [PARENT, partial, EMPTY, CHILD]
                with self.assertRaises(NotionError):
                    self.api.create_child(SOURCE, "例")
                self.assertEqual(self.call.call_count, 2)

    def test_markdown_cannot_add_mentions_media_or_change_other_pages(self):
        for body in ('<mention url="user://id" />', '<synced-block-reference url="id">text</synced-block-reference>',
                     "<page>nested</page>", "![画像](https://example.invalid/a.png)", "[link](javascript:alert(1))"):
            with self.assertRaises(NotionError):
                self.api.create_child(SOURCE, "研究会", body)
        self.call.assert_not_called()


class NotionTransportTest(unittest.TestCase):
    def test_grant_is_rechecked_between_duplicate_lookup_and_creation_or_update(self):
        api = Notion("test-token")
        api.before_write = Mock(side_effect=ValueError("連携解除済み"))
        with patch("src.notion_api.http.client.HTTPSConnection") as connect:
            conn = connect.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.side_effect = [json.dumps(v).encode() for v in (PARENT, EMPTY, SCHEMA, EMPTY, SCHEMA, PAGE)]
            with self.assertRaisesRegex(ValueError, "連携解除済み"):
                api.create_child(SOURCE, "研究会")
            with self.assertRaisesRegex(ValueError, "連携解除済み"):
                api.create(SOURCE, {"論文名": "新規"})
            with self.assertRaisesRegex(ValueError, "連携解除済み"):
                api.update(SOURCE, ID, {"確認済み": True})
            self.assertEqual(api.before_write.call_count, 3)
            self.assertEqual([c.args[0] for c in conn.request.call_args_list], ["GET", "GET", "GET", "POST", "GET", "GET"])
            self.assertTrue(conn.request.call_args_list[3].args[1].endswith("/query"))

    def test_connection_host_version_and_no_automatic_retries_or_redirects(self):
        with patch("src.notion_api.http.client.HTTPSConnection") as connect:
            conn = connect.return_value
            api = Notion("test-token")
            for status in (302, 401, 403, 404, 429, 500, 529):
                conn.reset_mock()
                conn.getresponse.return_value = Mock(status=status)
                with self.assertRaises(NotionUnauthorized if status == 401 else NotionError) as error:
                    api.sources()
                self.assertNotIn("test-token", str(error.exception))
                conn.request.assert_called_once()
            connect.assert_called_with("api.notion.com", timeout=8)
            self.assertEqual(conn.request.call_args.args, ("POST", "/v1/search"))
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Notion-Version"], "2026-12-01")
            conn.getresponse.return_value = Mock(status=200)
            conn.getresponse.return_value.read.return_value = json.dumps(EMPTY).encode()
            self.assertEqual(api.sources()["items"], [])
            conn.request.side_effect = TimeoutError("test-token")
            with self.assertRaises(NotionError) as error:
                api.sources()
            self.assertNotIn("test-token", str(error.exception))

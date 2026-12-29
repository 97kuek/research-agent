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

    def test_target_search_filters_removed_items_and_database_rows_with_or_without_query(self):
        for search, kind, row, title in (
            (self.api.sources, "data_source", SCHEMA, "論文"),
            (self.api.parents, "page", PARENT, "定例会議"),
        ):
            rows = [row, {**row, "id": OTHER, "in_trash": True}, {**row, "id": OTHER, "is_archived": True}]
            expected = {"id": SOURCE, "title": title}
            if kind == "page":
                rows.append(PAGE)
                expected["url"] = "https://www.notion.so/" + SOURCE.replace("-", "")
            for options in ({}, {"query": title}):
                with self.subTest(kind=kind, **options):
                    self.call.reset_mock()
                    self.call.return_value = {"results": rows, "next_cursor": "more", "has_more": True}
                    self.assertEqual(search("next", **options),
                                     {"items": [expected], "next_cursor": "more", "truncated": True})
                    self.call.assert_called_once_with("POST", "search", {
                        "filter": {"property": "object", "value": kind}, "page_size": 25,
                        "start_cursor": "next", **options,
                    })

    def test_invalid_title_query_does_not_fall_back_to_unfiltered_listing(self):
        for search in (self.api.sources, self.api.parents):
            for query in ("", "  ", [], "あ" * 241):
                with self.subTest(search=search.__name__, query=query), self.assertRaises(NotionError):
                    search(query=query)
        self.call.assert_not_called()

    def test_archived_source_cannot_be_written(self):
        self.call.return_value = {**SCHEMA, "is_archived": True}
        with self.assertRaises(NotionError):
            self.api.create(SOURCE, {"論文名": "例"})
        self.call.assert_called_once_with("GET", f"data_sources/{SOURCE}")

    def test_untitled_source_keeps_its_identity_without_guessing_a_name(self):
        for title in ([], None, [{"plain_text": "  "}]):
            with self.subTest(title=title):
                self.call.return_value = {**EMPTY, "results": [{**SCHEMA, "title": title}]}
                self.assertEqual(self.api.sources()["items"], [{"id": SOURCE, "title": f"無題（{SOURCE[:8]}）"}])

    def test_schema_identifies_the_database_and_lists_only_supported_fields(self):
        self.call.return_value = {**SCHEMA, "parent": {"type": "database_id", "database_id": ID}}
        schema = self.api.schema(SOURCE.replace("-", ""))
        self.call.assert_called_once_with("GET", "data_sources/" + SOURCE)
        self.assertEqual(schema["database_url"], URL)
        self.assertEqual(schema["title_property"], "論文名")
        self.assertEqual(schema["options"], {"分野": ["情報検索"], "タグ": ["比較"]})
        self.assertNotIn("人", schema["properties"])

    def test_only_ids_can_enter_request_paths(self):
        for item in ("../pages", "https://www.notion.so/" + ID, ID + "?foo", 0, None, []):
            for method, args in ((self.api.read, (SOURCE, item)), (self.api.search, (item, "検索"))):
                with self.subTest(method=method.__name__, item=item), self.assertRaises(NotionError):
                    method(*args)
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
        for reason, responses in (
            ("query", [{**EMPTY, "request_status": {"type": "incomplete"}}]),
            ("markdown", [{**EMPTY, "results": [PAGE]}, {**MARKDOWN, "truncated": True}]),
        ):
            with self.subTest(reason=reason):
                self.call.side_effect = responses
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
        for change in ({"parent": {"type": "data_source_id", "data_source_id": OTHER}},
                       {"in_trash": True}, {"is_archived": True}, {"id": OTHER}):
            with self.subTest(change=change):
                self.call.reset_mock()
                self.call.side_effect = [PAGE | change, SCHEMA, PAGE | change]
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
            with self.subTest(key=key):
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
            with self.subTest(properties=props, unique_by=key):
                self.call.reset_mock()
                self.call.return_value = SCHEMA
                with self.assertRaises(NotionError):
                    self.api.create(SOURCE, {"論文名": "実験", **props}, unique_by=key)
                self.call.assert_called_once_with("GET", f"data_sources/{SOURCE}")

    def test_incomplete_duplicate_check_stops_creation(self):
        for create, parent, title in ((self.api.create, SCHEMA, {"論文名": "実験"}),
                                      (self.api.create_child, PARENT, "実験")):
            for cursor in (None, "more"):
                with self.subTest(method=create.__name__, cursor=cursor):
                    self.call.reset_mock()
                    partial = {"results": [], "request_status": {"type": "incomplete"},
                               "has_more": bool(cursor), "next_cursor": cursor}
                    self.call.side_effect = [parent, partial]
                    with self.assertRaises(NotionError):
                        create(SOURCE, title)
                    self.assertEqual(self.call.call_count, 2)

    def test_update_only_writes_the_requested_properties(self):
        self.call.side_effect = [SCHEMA, PAGE, PAGE]
        result = self.api.update(SOURCE, ID, {"確認済み": True})
        self.assertEqual(result, {"id": ID, "url": URL})
        self.assertEqual(self.call.call_args.args, ("PATCH", f"pages/{ID}", {"properties": {"確認済み": {"checkbox": True}}}))

    def test_read_bound_parent_or_its_direct_child_only(self):
        self.call.return_value = PAGE
        with self.assertRaises(NotionError):
            self.api.parent(ID)
        self.call.side_effect = [PARENT, {**MARKDOWN, "id": SOURCE}, PARENT, CHILD, MARKDOWN]
        self.assertEqual(self.api.read_child(SOURCE, SOURCE)["text"], MARKDOWN["markdown"])
        self.assertEqual(self.api.read_child(SOURCE, ID)["url"], URL)
        for parent in (PAGE["parent"], {"type": "page_id", "page_id": OTHER}):
            with self.subTest(parent=parent):
                self.call.reset_mock()
                self.call.side_effect = [PARENT, {**CHILD, "parent": parent}]
                with self.assertRaises(NotionError):
                    self.api.read_child(SOURCE, ID)
                self.assertNotIn("/markdown", str(self.call.call_args_list))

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

    def test_markdown_cannot_add_mentions_media_or_change_other_pages(self):
        for body in ('<mention url="user://id" />', '<synced-block-reference url="id">text</synced-block-reference>',
                     "<page>nested</page>", "![画像](https://example.invalid/a.png)", "[link](javascript:alert(1))"):
            with self.subTest(body=body), self.assertRaises(NotionError):
                self.api.create_child(SOURCE, "研究会", body)
        self.call.assert_not_called()


class NotionTransportTest(unittest.TestCase):
    def setUp(self):
        self.api = Notion("test-token")
        self.connect = self.enterContext(patch("src.notion_api.http.client.HTTPSConnection"))
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200

    def test_grant_is_rechecked_between_duplicate_lookup_and_creation_or_update(self):
        self.api.before_write = Mock(side_effect=ValueError("連携解除済み"))
        for write, args, responses, methods in (
            (self.api.create_child, ("研究会",), (PARENT, EMPTY), ["GET", "GET"]),
            (self.api.create, ({"論文名": "新規"},), (SCHEMA, EMPTY), ["GET", "POST"]),
            (self.api.update, (ID, {"確認済み": True}), (SCHEMA, PAGE), ["GET", "GET"]),
        ):
            with self.subTest(method=write.__name__):
                self.api.before_write.reset_mock()
                self.conn.request.reset_mock()
                self.response.read.side_effect = [json.dumps(v).encode() for v in responses]
                with self.assertRaisesRegex(ValueError, "連携解除済み"):
                    write(SOURCE, *args)
                self.api.before_write.assert_called_once_with()
                calls = self.conn.request.call_args_list
                self.assertEqual([c.args[0] for c in calls], methods)
                if "POST" in methods:
                    self.assertTrue(calls[-1].args[1].endswith("/query"))

    def test_connection_host_version_and_no_automatic_retries_or_redirects(self):
        self.response.read.return_value = json.dumps(EMPTY).encode()
        self.assertEqual(self.api.sources()["items"], [])
        self.connect.assert_called_once_with("api.notion.com", timeout=8)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/search"))
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Notion-Version"], "2026-12-01")
        for status in (302, 401, 403, 404, 429, 500, 529, "timeout"):
            with self.subTest(status=status):
                self.conn.request.reset_mock()
                self.response.status = status
                self.conn.request.side_effect = TimeoutError("test-token") if status == "timeout" else None
                with self.assertRaises(NotionUnauthorized if status == 401 else NotionError) as error:
                    self.api.sources()
                self.assertNotIn("test-token", str(error.exception))
                self.conn.request.assert_called_once()

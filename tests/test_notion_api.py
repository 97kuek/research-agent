"""外部通信を使わず、Notion に送る宛先、共有範囲、重複防止を確認する。"""

import io
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src import request_tools
from src.notion_api import Notion, NotionError, NotionTemporaryError

SOURCE = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
ID = "00000000-0000-4000-8000-000000000003"
URL = "https://www.notion.so/" + ID.replace("-", "")
SCHEMA = {
    "object": "data_source", "id": SOURCE, "title": [{"plain_text": "論文"}],
    "properties": {"論文名": {"type": "title"}, "DOI": {"type": "rich_text"}, "確認済み": {"type": "checkbox"},
                   "会期": {"type": "date"}, "募集開始": {"type": "date"}, "締切": {"type": "date"}},
}
PAGE = {
    "object": "page", "id": ID, "url": "https://untrusted.invalid/",
    "parent": {"type": "data_source_id", "data_source_id": SOURCE},
    "properties": {"論文名": {"type": "title", "title": [{"plain_text": "定例会議"}]}},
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

    def test_search_only_returns_active_targets_of_the_requested_kind(self):
        with self.assertRaises(NotionError):
            self.api.targets("block")
        self.call.assert_not_called()
        for kind, row, removed in (
            ("database", SCHEMA, [{**SCHEMA, "is_archived": True}]),
            ("page", PARENT, [PAGE, {**CHILD, "in_trash": True}]),
        ):
            with self.subTest(kind=kind):
                self.call.return_value = {"results": [row, *removed], "next_cursor": "more"}
                result = self.api.targets(kind, "start", query=" 例 ")
                self.assertEqual([item["id"] for item in result["items"]], [SOURCE])
                self.assertEqual(result["next_cursor"], "more")
                self.call.assert_called_with("POST", "search", {
                    "filter": {"property": "object", "value": row["object"]}, "page_size": 25,
                    "start_cursor": "start", "query": "例"})
                self.assertNotIn("schema", result["items"][0])

        self.call.return_value = {**EMPTY, "results": [SCHEMA]}
        self.assertNotIn("schema", self.api.targets("database")["items"][0])
        self.call.reset_mock()
        target, = self.api.targets("database", query="論文")["items"]
        self.assertEqual(target["schema"]["properties"]["DOI"], "rich_text")
        self.call.assert_called_once()
        # 通常の受信上限を超える選択肢も、保存先を絞った後の列照会では全件取得できる。
        options = [{"name": f"{i}-" + "題" * 75} for i in range(1200)]
        tags = {"type": "multi_select", "multi_select": {"options": options}}
        large = SCHEMA | {"properties": SCHEMA["properties"] | {"分類": tags}}
        self.call.return_value = {**EMPTY, "results": [large]}
        target, = self.api.targets("database", query="論文")["items"]
        self.assertEqual(target["id"], SOURCE)
        self.assertEqual(target["schema"]["properties"]["分類"], "multi_select")
        self.assertNotIn("options", target["schema"])
        self.assertIn("database", target["schema"]["hint"])
        self.call.return_value = large
        data = request_tools._result(json.dumps(self.api.schema(SOURCE), ensure_ascii=False))
        with patch.object(request_tools.socket, "socket") as socket:
            socket.return_value.__enter__.return_value.makefile.return_value = io.BytesIO(
                json.dumps(data, ensure_ascii=False).encode() + b"\n")
            reply = request_tools._call(Path("."), {"notion": {"k": {"write": False}}},
                                        "find_notion_targets", {"database": "k"})
        self.assertEqual(json.loads(reply["content"][0]["text"])["options"]["分類"], [o["name"] for o in options])

        linked = {**SCHEMA, "url": "https://untrusted.invalid/", "parent": {"type": "database_id", "database_id": ID}}
        self.call.return_value = {**EMPTY, "results": [linked, {**SCHEMA, "id": OTHER}]}
        first, second = self.api.targets("database", query="論文")["items"]
        self.assertEqual(first["database_url"], URL)
        self.assertNotIn("database_url", second)
        self.assertNotIn("schema", first)
        for rows in ([{**SCHEMA, "properties": {"締切": {"type": "date"}}}],
                     [{**SCHEMA, "properties": {"題名": {"type": "title"}, "分類": {"type": "select"}}}]):
            self.call.return_value = {**EMPTY, "results": rows}
            self.assertTrue(all("schema" not in item for item in self.api.targets("database", query="論文")["items"]))

    def test_archived_source_cannot_be_written(self):
        self.call.return_value = {**SCHEMA, "is_archived": True}
        with self.assertRaises(NotionError):
            self.api.create(SOURCE, {"論文名": "例"})
        self.call.assert_called_once_with("GET", f"data_sources/{SOURCE}")

    def test_foreign_or_removed_pages_are_never_read_or_changed(self):
        for change in ({"parent": {"type": "data_source_id", "data_source_id": OTHER}}, {"in_trash": True}):
            with self.subTest(change=change):
                self.call.reset_mock()
                self.call.side_effect = [PAGE | change, SCHEMA, PAGE | change]
                with self.assertRaises(NotionError):
                    self.api.read(SOURCE, ID)
                with self.assertRaises(NotionError):
                    self.api.update(SOURCE, ID, {"確認済み": True})
                self.assertEqual([c.args[0] for c in self.call.call_args_list], ["GET"] * 3)
                self.assertNotIn("/markdown", str(self.call.call_args_list))

    def test_foreign_query_result_cannot_leak_content(self):
        self.call.return_value = {**EMPTY, "results": [PAGE]}
        for query in (None, "検索"):
            with self.assertRaises(NotionError):
                self.api.search(OTHER, query)
        self.assertEqual(self.call.call_count, 2)

    def test_list_and_read_dates_and_search_page_text(self):
        period = {"start": "2028-02-29T09:00:00+09:00", "end": "2028-03-02T15:00:00+09:00"}
        fields = {**PAGE["properties"], "開催期間": {"type": "date", "date": {**period, "time_zone": None}},
                  "締切": {"type": "date", "date": {"start": "2026-12-31", "end": None}},
                  "別の列": {"type": "rich_text", "rich_text": [{"plain_text": "本文以外"}]}}
        page = {**PAGE, "properties": fields}
        data = {**EMPTY, "results": [page], "next_cursor": "next"}
        self.call.side_effect = [data, page, MARKDOWN, data, MARKDOWN, PARENT, {**EMPTY, "results": [BLOCK]}]
        result = self.api.search(SOURCE, cursor="start")
        self.call.assert_called_once()
        self.assertEqual(self.call.call_args.args[2]["start_cursor"], "start")
        self.assertEqual(result["items"], [{"title": "定例会議", "id": ID, "url": URL,
                                            "dates": {"開催期間": period, "締切": "2026-12-31"}}])
        self.assertEqual(result["next_cursor"], "next")
        self.assertTrue(result["truncated"])
        properties = self.api.read(SOURCE, ID)["properties"]
        self.assertEqual(properties["開催期間"], period)
        self.assertEqual(properties["締切"], "2026-12-31")
        self.assertIn("精度", self.api.search(SOURCE, "検索時間")["items"][0]["snippet"])
        self.assertEqual(self.api.search_children(SOURCE)["items"], [{"title": "研究会", "id": ID, "url": URL}])

    def test_create_checks_title_then_writes_dates_to_the_selected_database(self):
        period = {"start": "2028-02-29", "end": "2028-03-02"}
        self.call.side_effect = [SCHEMA, EMPTY, PAGE]
        result = self.api.create(SOURCE, {"論文名": "研究会", "募集開始": "2027-12-01", "締切": "2028-01-31", "会期": period})
        self.assertEqual(result, {"id": ID, "url": URL, "created": True})
        _, check, write = self.call.call_args_list
        self.assertEqual(check.args[2]["filter"], {"property": "論文名", "title": {"equals": "研究会"}})
        self.assertEqual(write.args[2]["parent"], PAGE["parent"])
        props = write.args[2]["properties"]
        self.assertEqual(props["募集開始"], {"date": {"start": "2027-12-01"}})
        self.assertEqual(props["締切"], {"date": {"start": "2028-01-31"}})
        self.assertEqual(props["会期"], {"date": period})

    def test_duplicate_doi_returns_existing_page_without_writing(self):
        self.call.side_effect = [SCHEMA, {**EMPTY, "results": [PAGE]}]
        result = self.api.create(SOURCE, {"論文名": "別名", "DOI": "10.1234/example"}, unique_by="DOI")
        self.assertEqual(result, {"id": ID, "url": URL, "created": False})
        self.assertEqual(self.call.call_args.args[2]["filter"]["property"], "DOI")
        self.assertEqual(self.call.call_count, 2)
        self.call.reset_mock()
        self.call.side_effect = [SCHEMA, {**EMPTY, "results": [{**PAGE, "in_trash": True}]}]
        with self.assertRaisesRegex(NotionError, "ゴミ箱"):
            self.api.create(SOURCE, {"論文名": "別名", "DOI": "10.1234/example"}, unique_by="DOI")
        self.assertEqual(self.call.call_count, 2)

    def test_incomplete_duplicate_check_stops_creation(self):
        partial = {**EMPTY, "request_status": {"type": "incomplete"}}
        for create, parent, title, cursor in (
            (self.api.create, SCHEMA, {"論文名": "実験"}, None),
            (self.api.create_child, PARENT, "実験", None),
            (self.api.create_child, PARENT, "実験", "more"),
        ):
            with self.subTest(method=create.__name__, cursor=cursor), self.assertRaises(NotionError):
                self.call.side_effect = [parent, {**partial, "has_more": bool(cursor), "next_cursor": cursor}]
                create(SOURCE, title)

    def test_update_only_writes_the_requested_properties(self):
        self.call.side_effect = [SCHEMA, PAGE, PAGE]
        result = self.api.update(SOURCE, ID, {"確認済み": True})
        self.assertEqual(result, {"id": ID, "url": URL})
        self.assertEqual(self.call.call_args.args, ("PATCH", f"pages/{ID}", {"properties": {"確認済み": {"checkbox": True}}}))

    def test_invalid_or_reversed_dates_stop_before_write(self):
        self.call.return_value = SCHEMA
        for value in (
            "2027-02-29",
            {"start": "2028-02-29"},
            {"start": "2028-02-29", "end": None},
            {"start": "20280229", "end": "2028-03-01"},
            {"start": "2028-02-29", "end": "2028-02-30"},
            {"start": "2028-03-01", "end": "2028-02-29"},
            {"start": "2028-02-29", "end": "2028-03-01", "extra": True},
        ):
            with self.subTest(value=value):
                self.call.reset_mock()
                with self.assertRaises(NotionError):
                    self.api.update(SOURCE, ID, {"会期": value})
                self.call.assert_called_once_with("GET", f"data_sources/{SOURCE}")

    def test_child_read_rejects_pages_with_another_parent(self):
        foreign = {**CHILD, "parent": {"type": "page_id", "page_id": OTHER}}
        self.call.side_effect = [PARENT, MARKDOWN | {"id": SOURCE}, PARENT, CHILD, MARKDOWN, PARENT, foreign]
        self.assertEqual(self.api.read_child(SOURCE, SOURCE)["id"], SOURCE)
        self.assertEqual(self.api.read_child(SOURCE, ID)["text"], MARKDOWN["markdown"])
        with self.assertRaises(NotionError):
            self.api.read_child(SOURCE, ID)
        self.assertEqual(sum("/markdown" in c.args[1] for c in self.call.call_args_list), 2)

    def test_child_creation_checks_following_pages_and_stops_on_uncertainty(self):
        first = {"results": [], "next_cursor": "next", "has_more": True}
        self.call.side_effect = [PARENT, first, {**EMPTY, "results": [BLOCK]}, PARENT, *([first] * 5)]
        self.assertEqual(self.api.create_child(SOURCE, "研究会"), {"id": ID, "url": URL, "created": False})
        with self.assertRaises(NotionError):
            self.api.create_child(SOURCE, "別件")
        self.assertTrue(all(c.args[0] == "GET" for c in self.call.call_args_list))

    def test_markdown_cannot_change_other_pages_or_embed_active_links(self):
        for body in ('<synced-block-reference url="id">text</synced-block-reference>', "[link](javascript:alert(1))"):
            with self.subTest(body=body), self.assertRaises(NotionError):
                self.api.create_child(SOURCE, "研究会", body)
        self.call.assert_not_called()


class NotionTransportTest(unittest.TestCase):
    def setUp(self):
        self.api = Notion("test-token")
        self.conn = self.enterContext(patch("src.notion_api.http.client.HTTPSConnection")).return_value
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

    def test_access_check_distinguishes_revocation_from_temporary_failure(self):
        self.response.read.return_value = b'{"object":"data_source",'
        for status in (200, 403, 404, 408, 429, 503):
            with self.subTest(status=status):
                self.response.status = status
                with self.assertRaises(NotionError) as error:
                    self.api.schema(SOURCE)
                self.assertEqual(isinstance(error.exception, NotionTemporaryError), status not in (403, 404))

    def test_lost_create_response_never_repeats_the_write_or_exposes_the_token(self):
        self.response.read.side_effect = [json.dumps(SCHEMA).encode(), json.dumps(EMPTY).encode(),
                                          TimeoutError("test-token")]
        with self.assertRaises(NotionTemporaryError) as error:
            self.api.create(SOURCE, {"論文名": "実験"})
        self.assertNotIn("test-token", str(error.exception))
        self.assertEqual([c.args[1] for c in self.conn.request.call_args_list].count("/v1/pages"), 1)

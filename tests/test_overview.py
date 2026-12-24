import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from research_agent.domain.review import Review, find_entries
from research_agent.domain.sessions import research_context
from research_agent.domain.verification import grounded
from research_agent.infrastructure.cli import experiment_commands
from research_agent.infrastructure.entrypoints import cli
from research_agent.infrastructure.slack.overview import render, view
from research_agent.infrastructure.storage import experiments, ledger, manifests, overview, research


class OverviewTest(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        research.initialize(self.work)
        self.note = self.work / "RESEARCH.md"
        self.log = self.work / "EXPERIMENTS.md"

    def record(self, name, note="score=4"):
        return ledger.record(self.work, "C1", name, note)[0]

    def snapshot(self):
        return overview.snapshot(self.work, "C1", {})

    def test_report_links_only_visible_experiments_and_keeps_notes_private(self):
        recent = self.record("recent")
        data = self.snapshot()
        data["hypotheses"] = [("差は <5% か", "検証中", [recent, "C1:local:older"])]
        data["reviews"] = [("結果 <script>alert(0)</script>", [recent])]
        data["rows"][0]["title"] = "試験 <A>"
        data["active"] = {"実行中": 1}
        summary, (_, html) = render(data)
        self.assertIn("1件が実行中", summary)
        self.assertNotIn("試験", summary)
        self.assertNotIn(recent, summary)
        self.assertNotIn("<script>", html)
        self.assertIn("試験 &lt;A&gt;", html)
        self.assertIn("差は &lt;5% か", html)
        self.assertEqual(html.count('href="#run-0"'), 2)
        self.assertIn('id="run-0"', html)
        self.assertNotIn("C1:local:older", html)
        self.assertNotIn('href="#run-1"', html)
        self.assertIn("data:font/woff2;base64,", html)
        self.assertNotIn("url(https:", html)

    def test_old_headings_and_next_decision_reach_both_views(self):
        text = ("## 研究の問い\n何を測るか\n## 今の比較基準\n精度\n"
                "## 決めたことと理由\n条件を固定\n## まだ決めていないこと\n件数\n"
                "## 過去の経緯\n" + "本文" * 4000 + "\n## 次の判断\n追試の要否")
        self.note.write_text(text)
        data = self.snapshot()
        self.assertEqual(data["sections"]["未解決の課題"], "件数")
        self.assertNotIn("本文", render(data)[1][1])
        for expected in ("何を測るか", "精度", "条件を固定", "追試の要否"):
            self.assertIn(expected, research_context(text)["decisions"])
            self.assertIn(expected, render(data)[1][1])
        self.assertEqual(self.note.read_text(), text)

    def test_legacy_status_uses_only_local_monitoring_evidence(self):
        keys = []
        for i, code in enumerate((0, 1, None, True)):
            folder = self.work / f"outbox/1.0/.experiments/C1/{i}.0"
            folder.mkdir(parents=True)
            if code is None:
                (folder / "started.json").write_text('{"started":1,"locked":true}')
            else:
                (folder / "result.json").write_text(json.dumps({"exit_code": code}))
            key = f"C1:1.0:{i}.0"
            ledger.append(self.log, key, "## test\nscore=4")
            keys.append(key)
        rows = overview.compare(self.work, "C1", keys)["runs"]
        self.assertEqual([row["status"] for row in rows], ["完了", "失敗", "中断", "未確認"])
        self.assertEqual(rows[0]["metrics"], {"score": "4"})
        self.assertTrue(all(not row["metrics"] for row in rows[1:]))
        self.assertIn("監視記録から確認", render(self.snapshot())[1][1])
        self.assertFalse(list(self.work.rglob("manifest.json")))

    def test_empty_report_does_not_suggest_that_experiments_were_found(self):
        summary, (_, html) = render(self.snapshot())
        self.assertIn("研究メモも実験記録もまだありません", summary)
        self.assertNotIn('href="#reviews"', html)
        self.assertNotIn("<table>", html)

    def test_large_overview_fits_slack_and_treats_notes_as_plain_text(self):
        self.note.write_text("## 研究テーマ\n<!channel>\n## 仮説の検証状況\n### " + "問" * 5000 + "\n" + "仮説｜未検証｜—\n" * 120)
        blocks = view(self.snapshot())["blocks"]
        self.assertLessEqual(len(blocks), 100)
        self.assertIn("続き", blocks[-1]["text"]["text"])
        for block in blocks:
            self.assertEqual(block["text"]["type"], "plain_text")
            self.assertLessEqual(len(block["text"]["text"]), 150 if block["type"] == "header" else 3000)

    def test_only_cited_older_runs_are_included_once(self):
        first = self.record("first")
        hidden = self.record("hidden")
        second = self.record("second")
        for i in range(12):
            self.record(f"new{i}")
        self.note.write_text(f"## 仮説の検証状況\n改善する｜支持｜{first}\n## 次の判断\n{first} を追試する")
        review = Review.parse(json.dumps({"sources": [second], "finding": "score=4"}), ledger.entries(self.work, "C1"), None)
        self.note.write_text(review.update(self.note.read_text(), "2026-12-18"))
        data = self.snapshot()
        self.assertEqual(len(data["rows"]), 12)
        self.assertEqual([row["id"] for row in data["older"]], [second, first])
        html = render(data)[1][1]
        self.assertIn('href="#run-12"', html)
        self.assertEqual(html.count('href="#run-13"'), 2)
        self.assertEqual(html.count('id="run-13"'), 1)
        self.assertNotIn(hidden, html)

    def test_withdrawal_flags_related_decision_without_replacing_unrelated_policy(self):
        key, other = self.record("bad"), self.record("good")
        self.note.write_text(f"## 次の判断\n{key} を採用\n## 決めた方針と理由\n{other} を継続")
        self.log.write_text(self.log.read_text().replace("score=4", "score=4\n<!-- correction -->", 1))
        before = self.note.read_bytes()
        data = self.snapshot()
        self.assertEqual(list(data["checks"]), ["次の判断"])
        self.assertEqual(data["rows"][1]["status"], "有効な記録なし")
        message, (_, html) = render(data)
        self.assertIn("根拠を確認できない", message)
        page = str(view(data))
        self.assertIn("次の判断（要確認）", page)
        self.assertNotIn("を採用", page)
        self.assertIn("を継続", page)
        self.assertNotIn(key, message)
        self.assertIn("次の判断（要確認）", html)
        self.assertNotIn("決めた方針と理由（要確認）", html)
        self.assertIn('<summary>記録時の内容</summary><a href="#run-1">訂正・撤回の記録</a> を採用', html)
        self.assertEqual(self.note.read_bytes(), before)

    def test_unlinked_memo_and_changed_ledger_are_not_certified_by_file_time(self):
        self.record("bad")
        self.note.write_text("## 未解決の課題\n再測定\n## 決めた方針と理由\n採用")
        os.utime(self.note, (1000, 1000))
        os.utime(self.log, (2000, 2000))
        data = self.snapshot()
        self.assertEqual((data["note_time"], data["ledger_time"]), (1000, 2000))
        self.assertFalse(data["checks"])
        self.assertIn("研究メモより新しい実験記録があります", render(data)[1][1])
        self.log.write_text(self.log.read_text() + "\n<!-- correction -->\nscore=2\n")
        os.utime(self.log, (500, 500))
        data = self.snapshot()
        self.assertEqual(set(data["checks"]), {"未解決の課題", "決めた方針と理由"})
        self.assertNotIn("研究メモより新しい実験記録があります", render(data)[1][1])
        self.assertEqual(data["rows"][0]["metrics"], {"score": "2"})

    def test_missing_source_cannot_back_a_decision(self):
        self.note.write_text("## 次の判断\nC1:local:missing と比較")
        data = self.snapshot()
        self.assertIn("次の判断", data["checks"])
        self.assertFalse(data["sources"]["次の判断"])
        self.assertNotIn('href="#run-', render(data)[1][1])

    def test_questions_group_hypotheses_without_guessing_or_exposing_internal_ids(self):
        key = self.record("first")
        self.note.write_text(f"""## 研究テーマ
検索の高速化
## 今の問い
何を変えるか
## 仮説の検証状況
- 帰属未定｜検証中｜—
### 条件 <A> は有効か
- 再現率が上がる｜支持｜{key}
### 応答は速いか
- 待ち時間が減る｜未検証｜—
## 次の判断
{key} と比較
""")
        data = self.snapshot()
        self.assertEqual(data["hypotheses"], [("帰属未定", "検証中", [])])
        self.assertEqual(data["questions"]["条件 <A> は有効か"], [("再現率が上がる", "支持", [key])])
        html = render(data)[1][1]
        main, details = html.split('id="runs"', 1)
        labels = ["検索の高速化", "条件 &lt;A&gt; は有効か", "再現率が上がる", "応答は速いか", "待ち時間が減る", "帰属未定", "何を変えるか"]
        self.assertEqual(sorted(labels, key=main.index), labels)
        self.assertNotIn(key, main)
        self.assertNotIn("承認待ち", main)
        self.assertNotIn(key, details)
        self.assertEqual(main.count("仮説1</span>"), 3)
        self.assertIn("score=4", main)
        self.assertIn("手動で追加", main)
        self.assertIn("記載なし", main)

    def test_overview_puts_comparisons_in_context_and_links_by_name(self):
        for i in range(2):
            folder = self.work / f"outbox/1.0/.experiments/C1/{i}.0"
            folder.mkdir(parents=True)
            (folder / "result.json").write_text(json.dumps({"exit_code": i}))
            ledger.append(self.log, f"C1:1.0:{i}.0", f"## 12/03 10:00 評価{i}\n- 結果：差を確認\n"
                          f"- 比較条件：基準と <方式{i}>\n- 主な数値：Recall={80+i}% F1=0.5\nseed=42")
        self.note.write_text("""## 研究テーマ
検索
## 仮説の検証状況
### 精度は上がるか
- 検索が改善する｜支持｜C1:1.0:0.0 C1:1.0:0.0
- 別の条件でも改善する｜支持｜C1:1.0:1.0
### 未評価の問い
- 速度も上がる｜未検証｜—
""")
        html = render(self.snapshot())[1][1]
        main, detail = html.partition("</style>")[2].split('id="runs"', 1)
        slack = str(view(self.snapshot()))
        labels = ["検索", "RQ1", "仮説1", "評価0", "基準と <方式0>", "Recall=80%", "F1=0.5", "仮説2", "根拠を要確認", "失敗", "RQ2"]
        self.assertEqual(labels, sorted(labels, key=slack.index))
        self.assertNotIn("C1:", slack)
        self.assertNotIn("seed=42", slack)
        self.assertNotIn("Recall=81%", slack)
        self.assertIn("seed=42", str(view(self.snapshot(), details=True)))
        self.assertLess(main.index("研究メモ"), main.index("<h1>"))
        self.assertNotIn("書体　", html)
        self.assertIn("font-license", html)
        self.assertEqual(main.count('href="#run-1"'), 1)
        labels = ["RQ1", "仮説1", "実験名", "比較条件", "主な数値", 'href="#run-1">評価0</a>',
                  "基準と &lt;方式0&gt;", "Recall=80%", "F1=0.5", "仮説2", "根拠を要確認", "失敗", "RQ2"]
        self.assertEqual(labels, sorted(labels, key=main.index))
        self.assertIn("仮説1", main.split("RQ2")[1])
        self.assertNotIn("seed=42", main)
        self.assertIn("seed=42", detail)
        self.assertNotIn("Recall=81%", html)
        self.assertNotIn("12/03 10:00", main)
        self.assertNotIn("C1:1.0:", html)

    def test_priority_over_large_ledger_and_ambiguous_metrics(self):
        note = " ".join(f"extra{i}={i}" for i in range(21))
        key = self.record("baseline", note + "\n- 主な数値：z=0% y=2 y=3 x=1 w=4\n- 期間：10分")
        self.note.write_text(f"## 仮説の検証状況\n性能が上がる｜検証中｜{key}\n## 次の判断\n[実験 1](EXPERIMENTS.md#{key}) を確認")
        main, details = render(self.snapshot())[1][1].split('id="runs"', 1)
        self.assertIn('>baseline</a> を確認', main)
        self.assertLess(main.index("z=0%"), main.index("y=要確認"))
        self.assertIn("x=1", main)
        self.assertNotIn("w=4", main)
        self.assertNotIn("extra0=0", main)
        self.assertIn("extra0=0", details)
        self.assertIn("10分", details)
        self.assertIn("ほか5項目", details)

    def test_late_questions_and_qualified_states_keep_their_evidence(self):
        key = self.record("later")
        ref = f"[追試 <A>](EXPERIMENTS.md#{key})"
        self.assertIn(f'<a id="{key}"></a>', self.log.read_text())
        self.note.write_text("## 分かったこと\n" + ref + "で改善した。\n## 仮説の検証状況\n### 問いA\n"
                             + "仮説A｜未検証｜—\n" * 120 + f"### 問いB\n仮説B｜支持（条件付き）｜{ref}\n仮説C｜保留｜—")
        data = self.snapshot()
        self.assertEqual(len(data["questions"]["問いA"]), 120)
        self.assertEqual(data["questions"]["問いB"], [("仮説B", "支持（条件付き）", [key]), ("仮説C", "保留", [])])
        html = render(data)[1][1].split('id="runs"')[0]
        self.assertIn('<a href="#run-0">追試 &lt;A&gt;</a>', html)
        self.assertIn("仮説B", html)
        self.assertNotIn(key, html)
        self.log.write_text(self.log.read_text().replace("score=4", "- 結果："))
        data = self.snapshot()
        self.assertIn("分かったこと", data["checks"])
        self.assertEqual(data["questions"]["問いB"][0][1], "根拠を要確認")

    def test_cli_roundtrip_without_slack_or_model(self):
        def run(*args, text=""):
            with (patch.object(sys, "argv", ["research-agent", *args]), patch.object(sys, "stdin", io.StringIO(text)),
                  chdir(self.work), redirect_stdout(io.StringIO()) as output, patch.object(cli, "check", side_effect=AssertionError)):
                cli.main()
                return output.getvalue()
        self.assertIn("C1:local:base", run("record", "C1", "base", text="F1=0"))
        self.assertIn("登録済み", run("record", "C1", "base", text="F1=0"))
        self.assertIn("記録しました", run("record", "C1", "new", text="F1=0.81"))
        self.assertIn("F1=0.81", run("overview", "C1"))
        data = json.loads(run("compare", "C1:local:base", "C1:local:new"))
        self.assertEqual(data["runs"][0]["metrics"], {"F1": "0"})
        with self.assertRaises(ValueError):
            self.record("base", "F1=9")
        self.assertEqual(len(self.snapshot()["rows"]), 2)
        self.assertFalse((self.work / "outbox").exists())

    def test_no_fake_approval_or_foreign_record(self):
        self.record("trial")
        original = self.log.read_bytes()
        for name, body in (("../../other", "test"), ("a", "## x"), ("a", "<!-- research-agent:C2:1.1:2.3 -->"), ("a", "x"*4001)):
            with self.assertRaises(ValueError):
                self.record(name, body)
        with self.assertRaises(ValueError):
            ledger.record(self.work, "C2", "foreign", "score=0")
        self.assertEqual(self.log.read_bytes(), original)
        with self.assertRaises(ValueError):
            overview.snapshot(self.work, "C2", {})
        self.log.rename(self.work / "other")
        self.log.symlink_to("other")
        with self.assertRaises(OSError):
            self.record("second")

    def test_concurrent_registration_is_idempotent(self):
        with ThreadPoolExecutor(6) as pool:
            ids = list(pool.map(self.record, [f"r{i%7}" for i in range(42)]))
        self.assertEqual(set(ids), set(ledger.entries(self.work, "C1")))
        self.assertEqual(self.log.read_text().count("<!-- research-agent:"), 7)

    def test_corrected_evidence_and_mixed_units(self):
        keys = [self.record("former", "score=100"), self.record("new", "score=0%"), self.record("conflict", "score=3 score=4")]
        self.note.write_text(f"## 今の問い\n<script>alert(1)</script>\n## 仮説の検証状況\n改善する｜支持｜{keys[0]}\n## 次の判断\n追試するか")
        review = Review.parse(json.dumps({"sources": keys[:1], "finding": "score=100"}), ledger.entries(self.work, "C1"), None)
        self.note.write_text(review.update(self.note.read_text(), "2026-12-18"))
        self.assertEqual(len(self.snapshot()["reviews"]), 1)
        self.log.write_text(self.log.read_text().replace("score=100", "score=100\n<!-- correction -->\nscore=1"))
        model = self.snapshot()
        self.assertEqual(model["hypotheses"][0][1], "根拠を要確認")
        _, (_, html) = render(model)
        self.assertNotIn("<script>", html)
        self.assertNotIn("score=100", html)
        self.assertIn("追試するか", html)
        self.assertIn("score=1", html)
        self.assertFalse(find_entries(self.log.read_text(), "C1", "100"))
        self.assertFalse(grounded(f"[{keys[0]}] score=4", ledger.entries(self.work, "C1")))
        result = experiment_commands.answer("agent-experiments --compare " + " ".join(keys), "C1:100", self.work)
        self.assertEqual([r["metrics"] for r in json.loads(result)["runs"]], [{"score": "1"}, {"score%": "0"}, {"score": None}])
        for invalid in (keys[:1], keys+keys, keys+["C2:local:other"]):
            with self.assertRaises(ValueError):
                overview.compare(self.work, "C1", invalid)

    def test_monitored_and_manual_records_have_different_provenance(self):
        keys = []
        for i in range(3):
            folder = self.work / f"outbox/1.0/.experiments/C1/{i}.0"
            folder.mkdir(parents=True)
            (folder / "metrics.json").write_text('{"score":4}')
            (folder / "watch.json").write_text(json.dumps({"conditions": {"dataset_version": f"v{i}"}}))
            manifests.capture(folder, ["true"])
            data = {"channel": "C1", "thread_ts": "1.0", "folder": str(folder), "status": "completed", "exit_code": 0}
            experiments.append_ledger(data, "trial", 0, False, None)
            with self.log.open("a") as f:
                f.write("score=4\n")
            keys.append(f"C1:1.0:{i}.0")
        (folder / "metrics.json").write_text('{"score":5}')
        self.note.write_text(f"## 決めた方針と理由\n{keys[2]} を採用")
        self.assertIn("決めた方針と理由", self.snapshot()["checks"])
        keys.append(self.record("manual"))
        runs = overview.compare(self.work, "C1", keys)["runs"]
        self.assertEqual(runs[1]["changes"]["declared.dataset_version"], ["v0", "v1"])
        self.assertEqual(runs[2]["status"], "測定ファイル変更")
        self.assertFalse(runs[2]["metrics"])
        self.assertEqual(runs[3]["status"], "手動で追加")
        self.assertNotIn("changes", runs[3])

    def test_pending_active_and_old_workspace(self):
        def record(work, ts):
            folder = work / f"outbox/1.0/.experiments/C1/{ts}"
            folder.mkdir(parents=True)
            return {"folder": str(folder), "channel": "C1", "status": "pending"}
        rows = {"C1:1.0:2.0": record(self.work, "2.0"), "C1:1.0:3.0": record(self.work, "3.0"),
                "C1:1.0:4.0": record(self.work / "old", "4.0")}
        (Path(rows["C1:1.0:2.0"]["folder"]) / "started.json").write_text('{"started":1}')
        self.assertEqual(overview.snapshot(self.work, "C1", rows)["active"], {"実行中": 1, "起動未確認": 1})

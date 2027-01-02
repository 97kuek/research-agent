"""実験の終了報告と夜間の棚卸しから、同じ研究で完了した実験だけを参照する。"""

from pathlib import Path

from . import config, controls, experiment_records, experiment_run, experiment_runner, slack_reader, threadstate


def _info(key, run):
    return dict(thread_key=key, title=slack_reader.redact(run["title"]),
                question=slack_reader.redact(run.get("question") or ""), ended_at=run["ended"],
                status="succeeded" if run["code"] == 0 else "failed")


def _folder(run):
    folder = experiment_run.output_folder(run)
    if experiment_runner.inspect_run(folder) != ("finished", run["code"]):
        raise ValueError("実験の終了記録を確認できません。")
    return folder


class History:
    """終了報告では今回の実験を除外。夜間は前回の確認分までに限り、読んだ出典を保持する。"""

    def __init__(self, work_dir, channel, scope, *, current=None, until=None):
        if (current is None) == (until is None):
            raise ValueError("終了報告の実験か夜間の確認時刻のどちらかを指定してください。")
        self.work_dir = work_dir
        self.channel = channel
        self.scope = scope
        self.current = current
        self.until = until
        self.used = False
        self._sources = {}
        self._digests = {}
        self._checked = {}

    def _eligible(self, key, run):
        if (not key.startswith(self.channel + ":")
                or not controls.readable_experiment(run, self.channel, config.ALLOWED_USER_IDS, self.scope)):
            return False
        rid = run.get("id")
        if not isinstance(rid, str) or not rid or rid == ".." or Path(rid).name != rid:
            return False
        if run.get("code") is None or run.get("ended") is None:
            return False
        phase = run.get("phase")
        finished = phase in ("sent", "unconfirmed", "reporting", "sending")
        if not finished and not (phase == "retry" and run.get("report")):
            return False
        if self.current is not None:
            return run["id"] != self.current["id"]
        return run["ended"] <= self.until

    def _remember(self, key, run):
        if self.until is not None:
            source = {k: run.get(k) for k in ("id", "owner", "title", "question", "ended", "code", "gpu_index")}
            if self._sources.setdefault(key, source) != source:
                raise ValueError("実験の出典が変わりました。")

    def descriptions(self):
        """管理者宛ての提案に、検索で見た研究固有の文が混ざっていないか照合する。"""
        return [_info(key, run) for key, run in self._sources.items()]

    def _get(self, key):
        if not key.startswith(self.channel + ":"):
            raise ValueError("同じ研究の実験を指定してください。")
        run = threadstate.get(key).get("experiment")
        if not self._eligible(key, run):
            raise ValueError("この実験の結果を確認できません。")
        self._remember(key, run)
        return run

    def search(self, query="", before=None):
        """候補は索引で探し、測定値と実行条件は指定された実験だけを照合する。"""
        term = query.strip().casefold()
        runs = threadstate.experiments(self.channel)
        if before and not self._eligible(before, runs.get(before)):
            raise ValueError("実験の検索の続きを確認できません。")
        matches = []
        for key, past in runs.items():
            if (not self._eligible(key, past)
                    or before and (past["ended"], key) >= (runs[before]["ended"], before)):
                continue
            item = _info(key, past)
            if term in item["title"].casefold() or term in item["question"].casefold():
                matches.append(item)
        matches.sort(key=lambda item: (item["ended_at"], item["thread_key"]), reverse=True)
        result = {"matches": matches[:10]}
        for item in result["matches"]:
            key = item["thread_key"]
            self._remember(key, runs[key])
        if len(matches) > 10:
            result["next_before"] = result["matches"][-1]["thread_key"]
        self.used = True
        return result

    def metrics(self, thread_key, **args):
        past = self._get(thread_key)
        page = experiment_records.metric_page(self.work_dir, thread_key, past, _folder(past),
                                              nightly=self.until is not None, checked=self._checked, **args)
        if self.until is not None:
            digest = page.pop("output_sha256")
            if self._digests.setdefault(thread_key, digest) != digest:
                raise ValueError("実験の出力ログが変わりました。")
            page["device"] = "CPU" if past["gpu_index"] < 0 else "GPU"
        else:
            page.update(command=slack_reader.redact(past["command"]), gpu_index=past["gpu_index"],
                        same_script=past["digest"] == self.current["digest"], permalink=past.get("permalink"))
        rows = page["rows"]
        page["rows"] = [row for row in rows if slack_reader.public_metric(row)]
        if len(page["rows"]) < len(rows):
            page["incomplete"] = "共有できない指標名や単位を含む測定行を省きました。"
        page.update(_info(thread_key, past))
        self.used = True
        return page

    def valid(self):
        """夜間の提案や記録を残す前に、候補の閲覧範囲と実際に読んだログだけを再照合する。"""
        try:
            for key in self._sources:
                past = self._get(key)
                if key in self._digests:
                    experiment_records.metric_page(self.work_dir, key, past, _folder(past), limit=1,
                                                   verified_digest=self._digests[key])
        except (OSError, ValueError):
            return False
        return True

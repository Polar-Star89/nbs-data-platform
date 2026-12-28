"""
Test the acceptance report with real tasks and a fake website. No request is sent.
用真实的任务程序和假的网站测试验收报告，不联网。
Run: python -m unittest
"""
import contextlib
import io
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import acceptance
import replacing
import storage
import tasks
from fetcher import is_lost, is_revised
from report import render_markdown
from test_fetcher import forget_all, ok
from test_storage import INDICATORS, values
from test_tasks import FakeRun, table


class TestAcceptance(FakeRun):
    texts = {"2025YY": "1.50", "2024YY": "2"}

    def answer(self, method, url, params=None, json=None, **_):
        table_id = params["cid"] if params else json["cid"]
        if params:
            return ok({"list": INDICATORS, "total": 2})
        return ok([]) if table_id in self.bad else ok(values({"code": "3", "id": table_id}, "ab", self.texts))

    def report(self, task_id, batch="8"):
        report, files = acceptance.make_report(task_id, batch)
        self.assertEqual(json.loads(Path(files["json_path"]).read_text(encoding="utf-8"))["summary"], report["summary"])
        return report

    def rows(self, report):
        return {r["table_id"]: r for r in report["table_results"]}

    def test_only_tables_of_the_task(self):
        tasks.run_task(self.make("other"))
        task_id = self.make("t1", "t2")
        tasks.run_task(task_id)
        report = self.report(task_id)
        self.assertEqual(set(self.rows(report)), {"t1", "t2"})
        self.assertEqual(report["summary"]["target_total"], 2)
        self.assertIn("BELOW_MIN_BATCH_SIZE:8:2<8", report["gate"]["blocking_reasons"])

    def test_reused_and_network(self):
        tasks.run_task(self.make("t1"))
        task_id = self.make("t1", "t2")
        tasks.run_task(task_id)
        rows = self.rows(self.report(task_id))
        self.assertEqual((rows["t1"]["reused"], rows["t1"]["network_requests"]), (True, 0))
        self.assertEqual((rows["t2"]["reused"], rows["t2"]["network_requests"]), (False, 2))
        self.assertEqual(rows["t1"]["version_id"], storage.list_versions(table("t1"))[0].name)

    def test_three_kinds_of_cells_that_are_not_there(self):
        # 指标 2023 年开始、2024 年结束，只返回了 2024 年：2023 年是应有但缺失，2022 年以前和 2025 年以后超出声明范围
        # the indicators go from 2023 to 2024, only 2024 is returned: 2023 is missing, everything else is outside the declared range
        self.texts = {"2024YY": "2"}
        dates = {"daterange_sdate": "2023-01-01 00:00:00", "daterange_edate": "2024-01-01 00:00:00"}
        task_id = self.make("t1")
        with patch(f"{__name__}.INDICATORS", [{**x, **dates} for x in INDICATORS]):
            tasks.run_task(task_id)
        report = self.report(task_id)
        row, outside = self.rows(report)["t1"], 2 * (datetime.now().year - 1948 + 1 - 2)
        self.assertEqual((row["not_offered_cells"], row["outside_cells"], row["missing_cells"], row["completeness"]), (0, outside, 2, "unknown"))
        summary = report["summary"]
        self.assertEqual([summary[k] for k in ("outside_table_count", "outside_cell_count", "missing_table_count", "missing_cell_count")], [1, outside, 1, 2])
        for lang, words in (("zh", ("已停更或超出声明范围", "应有但缺失")), ("en", ("Outside Declared Range", "Missing"))):
            lines = render_markdown(report, lang=lang).splitlines()
            head = next(n for n, line in enumerate(lines) if all(word in line for word in words))
            # 表头、分隔线和内容的列数一样，数字在对应的列里 / the same number of columns everywhere, the numbers are in the right ones
            columns = [line.strip("| ").split(" | ") for line in lines[head:head + 3]]
            self.assertEqual(len({len(x) for x in columns}), 1)
            place = next(n for n, x in enumerate(columns[0]) if words[0] in x)
            self.assertEqual(columns[2][place - 1:place + 2], ["0", str(outside), "2"])

    def test_failed_then_retried(self):
        self.bad = {"t2"}
        task_id = self.make("t1", "t2")
        tasks.run_task(task_id)
        row = self.rows(self.report(task_id))["t2"]
        self.assertEqual((row["completeness"], row["retried"], row["version_id"]), ("failed", False, None))
        self.assertTrue(row["failure_reason"])
        self.bad = set()
        tasks.retry_failed(task_id)
        tasks.run_task(task_id)
        row = self.rows(self.report(task_id))["t2"]
        self.assertTrue(row["retried"] and row["retry_succeeded"])
        self.assertNotEqual(row["completeness"], "failed")

    def test_not_handled_is_unknown(self):
        report = self.report(self.make("t1"))
        self.assertEqual(report["summary"]["unknown_count"], 1)
        self.assertFalse(report["gate"]["passed"])

    def test_damaged_after_the_task(self):
        """
        完整性要现在重新检查，不能照抄任务记录 / the task says it was fine, but the file is damaged now
        """
        task_id = self.make("t1")
        tasks.run_task(task_id)
        storage.batch_file(storage.list_versions(table("t1"))[0], 1).write_bytes(b"x")
        self.assertEqual(self.report(task_id)["summary"]["incomplete_count"], 1)

    def compare(self, before, now):
        """
        Fetch t1 twice with these texts, return the lines about lost values
        用这两组原文先后抓 t1 两次，返回报告里消失的数值。
        现在的程序不会换上内容变少的版本，所以模拟旧程序存下的 / this program would not use a version with less, so it is one of an older program
        """
        forget_all()
        self.texts = before
        tasks.run_task(self.make("t1"))
        self.texts = now
        task_id = self.make("t1", refresh=True)
        with patch.object(replacing, "why_not", return_value=None):
            tasks.run_task(task_id)
        report = self.report(task_id)
        lines = self.rows(report)["t1"]["unexplained_diff"]
        self.assertEqual("HAS_UNEXPLAINED_DIFF" in report["gate"]["blocking_reasons"], bool(lines))
        self.assertEqual(report["summary"]["unexplained_diff_item_count"], len(lines))
        return lines

    def test_lost_value(self):
        # 数值变成空值、特殊符号或文字，都是消失 / a number became empty, a sign or a text
        for now in ("", " ", None, "--", "-", "—", "…", "……", "...", "暂无", "12*"):
            with self.subTest(now):
                lines = self.compare({"2025YY": "1.50", "2024YY": "2"}, {"2025YY": "1.50", "2024YY": now})
                self.assertEqual(len(lines), 2)     # 两个指标 / two indicators

    def test_lost_cell(self):
        # 整个期间都不见了 / the whole period is not there any more
        lines = self.compare({"2025YY": "1.50", "2024YY": "2"}, {"2025YY": "1.50"})
        self.assertEqual(len(lines), 2)
        self.assertTrue(all("now no cell" in x for x in lines))

    def test_line_of_the_report(self):
        # 写明期间、地区、指标、旧值和新值，表写在同一行结果里 / period, area, indicator, old and new value
        line = self.compare({"2025YY": "1.50", "2024YY": "2"}, {"2025YY": "1.50", "2024YY": "--"})[0]
        old = storage.list_versions(table("t1"))[1].name
        self.assertRegex(line, rf"^period 2024年 \(2024YY\), area 全国 \(000000000000\), indicator 指标a +\(a\): '2' in {old}, now '--'$")
        text = max((storage.DATA / "reports").glob("*.md"), key=lambda p: p.name).read_text(encoding="utf-8")
        self.assertIn(line, text)
        self.assertIn("path 3:t1 (3:t1)", text)

    def test_what_is_not_lost(self):
        # 0、负数、小数都是数值；改成另一个数值是修订；本来就没有数值的不算 / numbers, corrections, and cells without a number before
        for before, now in (("0", "0"), ("1", "0"), ("1", "-1.5"), ("1", "0.001"), ("-2", "+3"), ("1", "12345678901234567890.12"),
                            ("", "--"), ("--", "--"), ("--", "1"), ("", "1"), (None, "")):
            with self.subTest((before, now)):
                self.assertEqual(self.compare({"2025YY": "1.50", "2024YY": before}, {"2025YY": "1.50", "2024YY": now}), [])
        # 0 和负数消失也要列出来 / 0 and negative numbers can be lost too
        for before in ("0", "-1.5", "0.001", "12345678901234567890.12"):
            with self.subTest(before):
                self.assertEqual(len(self.compare({"2025YY": "1", "2024YY": before}, {"2025YY": "1", "2024YY": "--"})), 2)

    def test_numbers_written_in_another_way(self):
        # 带逗号、全角、科学记数、带标注的数值，变成 --、…… 或暂无也是消失 / these are numbers too, and they can be lost
        for before in ("1,234", "1,234.5", "１２３", "1 234", "1e5", "1E+05", ".5", "5.", "\u22123", "12*", "<0.1", "约5", "12-15", "３.５％"):
            for now in ("", "--", "……", "暂无"):
                with self.subTest((before, now)):
                    self.assertTrue(is_lost(before, now))
            self.assertFalse(is_lost(before, before), before)
            self.assertFalse(is_lost(before, "7"), before)
        for before, now, revised in (("1,234", "1234", False), ("1,234", "1,235", True), ("１２３", "123", False), ("1e5", "100000", False),
                                     ("12*", "13", True), ("\u22123", "-3", False), ("--", "1", False), ("12-15", "12-16", False)):
            with self.subTest((before, now)):
                self.assertEqual((is_lost(before, now), is_revised(before, now)), (False, revised))
        # 没有数字的文字，变成另一段文字不算 / a text without digits that became another text is not lost
        self.assertEqual([is_lost("暂无", "--"), is_lost("--", "……"), is_lost("暂无", ""), is_lost("", "--")], [False, False, True, False])
        lines = self.compare({"2025YY": "1", "2024YY": "1,234"}, {"2025YY": "1", "2024YY": "--"})
        self.assertIn("'1,234' in ", lines[0])      # 原文照存，没有改写 / the original text is kept
        self.assertEqual(len(lines), 2)

    def test_corrected_numbers_are_listed(self):
        # 数值改成另一个数值：单独列出旧值和新值，不拦批次 / a corrected number is listed with both values and does not block
        self.assertEqual(self.compare({"2025YY": "1.50", "2024YY": "2"}, {"2025YY": "1.5", "2024YY": "2.1"}), [])
        path = max((storage.DATA / "reports").glob("*.json"), key=lambda p: p.name)
        report = json.loads(path.read_text(encoding="utf-8"))
        lines = report["table_results"][0]["value_revisions"]
        self.assertEqual((len(lines), report["summary"]["value_revision_count"]), (2, 2))       # 1.50 和 1.5 是同一个数 / the same number
        self.assertRegex(lines[0], r"^period 2024年 \(2024YY\), area 全国 .* indicator 指标a .*: '2' in \S+, now '2.1'$")
        self.assertNotIn("HAS_UNEXPLAINED_DIFF", report["gate"]["blocking_reasons"])
        self.assertIn(lines[0], path.with_suffix(".md").read_text(encoding="utf-8"))

    def test_first_batch_needs_all_databases(self):
        # 8 张都来自一个库，不能通过；六库都有才行 / eight tables of one database are not enough
        rows = [{"db_id": "3", "table_id": f"t{n}", "completeness": "complete", "version_id": "v", "reused": True, "network_requests": 0} for n in range(8)]
        for n, code in enumerate("123456"):
            tables = [{**row, "db_id": code} if row["table_id"] == f"t{n}" else row for row in rows]
        spread = [{**row, "db_id": "123456"[n % 6]} for n, row in enumerate(rows)]
        for results, reasons in ((rows, ["MISSING_DATABASES:1,2,4,5,6"]), (tables, ["MISSING_DATABASES:1,2,4,5"]), (spread, [])):
            task = {"tables": results}
            with patch.object(acceptance, "get_task", return_value=task), patch.object(acceptance, "table_result", side_effect=lambda row: {**row, "name": "x"}):
                report, _ = acceptance.make_report(1, "8")
            self.assertEqual((report["gate"]["blocking_reasons"], report["gate"]["passed"], report["summary"]["passed"]), (reasons, not reasons, not reasons))

    def test_same_cell_is_listed_once(self):
        # 几个旧版本都有这个数值，只列一次；保存的文件不变 / several older versions have it, listed once; the files do not change
        self.compare({"2025YY": "1", "2024YY": "2"}, {"2025YY": "1", "2024YY": "2"})
        self.texts = {"2025YY": "1", "2024YY": "--"}
        task_id = self.make("t1", refresh=True)
        with patch.object(replacing, "why_not", return_value=None):
            tasks.run_task(task_id)
        before = {p: p.read_bytes() for p in (storage.DATA / "archive").rglob("*") if p.is_file()}
        self.assertEqual(len(self.rows(self.report(task_id))["t1"]["unexplained_diff"]), 2)
        self.assertEqual({p: p.read_bytes() for p in (storage.DATA / "archive").rglob("*") if p.is_file()}, before)

    def test_next_batch_needs_the_one_before(self):
        task_id = self.make("t1")
        tasks.run_task(task_id)
        self.assertIn("MISSING_PREVIOUS_BATCH:8", self.report(task_id, "30")["gate"]["blocking_reasons"])
        self.report(task_id, "8")
        self.assertIn("PREVIOUS_BATCH_FAILED:8", self.report(task_id, "30")["gate"]["blocking_reasons"])

    def test_old_report_does_not_open_the_next_batch(self):
        # 任务甲通过，之后任务乙的新版本丢了数值：补跑甲的验收也不能放行下一批；新版本没问题时照样放行
        # task A passed, then task B lost a value: another report of A must not open the next batch. It does while the newer version is fine
        def complete(table, **changes):
            return [{**r, "status": r["status"] if r["status"] == "incomplete" else "complete"} for r in real(table)]
        real = acceptance.completeness.check_saved
        rules = patch.multiple("report", MIN_BATCH_TARGETS={"8": 1, "30": 1, "target": 1})
        with rules, patch.object(acceptance.completeness, "check_saved", complete), patch.object(acceptance, "DATABASES", {"3": ()}):
            first = self.make("t1")
            tasks.run_task(first)
            self.assertTrue(self.report(first)["gate"]["passed"])
            for texts, good in (({"2025YY": "1.50", "2024YY": "3"}, True), ({"2025YY": "1.50", "2024YY": "--"}, False)):
                with self.subTest(texts):
                    self.texts = texts
                    second = self.make("t1", refresh=True)
                    with patch.object(replacing, "why_not", return_value=None):
                        tasks.run_task(second)
                    self.assertTrue(self.report(first)["gate"]["passed"])       # 甲自己的报告照旧 / the report of A itself is as before
                    gate = self.report(first, "30")["gate"]
                    self.assertEqual((gate["passed"], gate["blocking_reasons"]), (good, [] if good else ["PREVIOUS_BATCH_FAILED:8"]))
            # 现在用的版本损坏，也不放行 / a damaged version does not open it either
            self.texts = {"2025YY": "1.50", "2024YY": "3"}
            tasks.run_task(self.make("t1", refresh=True))
            self.assertTrue(self.report(first, "30")["gate"]["passed"])
            storage.batch_file(storage.list_versions(table("t1"))[0], 1).write_bytes(b"x")
            self.assertFalse(self.report(first, "30")["gate"]["passed"])

    @contextlib.contextmanager
    def small_batches(self):
        """
        One table of one database is enough for a batch, and what is not wrong counts as complete
        一批只要一张表、一个库，没有查出问题的都算完整。
        """
        def complete(table, **changes):
            return [{**r, "status": r["status"] if r["status"] == "incomplete" else "complete"} for r in real(table)]
        real = acceptance.completeness.check_saved
        with patch.multiple("report", MIN_BATCH_TARGETS={"8": 1, "30": 1, "target": 1}), \
                patch.object(acceptance.completeness, "check_saved", complete), patch.object(acceptance, "DATABASES", {"3": ()}):
            yield

    def done(self, *names, refresh=False, by_force=False):
        """跑一个任务，返回编号。by_force 模拟旧程序，内容变少也换上 / run a task. by_force: like an older program, a version with less is used too"""
        task_id = self.make(*names, refresh=refresh)
        with patch.object(replacing, "why_not", return_value=None) if by_force else contextlib.nullcontext():
            tasks.run_task(task_id)
        return task_id

    def gates(self, *tables):
        """8、30、target 依次验收，返回各自是否通过。每一批的表：有没有出问题的那张都行 / check the three batches in order"""
        return [self.report(task_id, batch)["gate"]["passed"] for task_id, batch in zip(tables, ("8", "30", "target"), strict=True)]

    def test_three_batches_with_a_damaged_old_version(self):
        # 旧版本出了问题、内容变少的版本被旧程序换上：不管报告先做后做，后面的批次有没有这张表，都不能放行
        # an old version is damaged and a version with less is in use: no later batch may pass, whenever the report was made
        full, less = {"2025YY": "1.50", "2024YY": "2"}, {"2025YY": "1.50", "2024YY": "--"}
        folder = storage.table_folder(table("t1"))

        def nothing_known(old):     # 旧程序没有这些记录，只有任务记录 / an older program has no such records, only its tasks
            shutil.rmtree(old)
            storage.history_file(table("t1")).unlink()
            (storage.DATA / "index.db").unlink()
        damages = {"list": lambda old: (old / storage.LAST_FILE).unlink(), "response": lambda old: storage.batch_file(old, 1).write_bytes(b"x"),
                   "indicators": lambda old: storage.batch_file(old, 0).write_bytes(b"x"), "folder": shutil.rmtree, "only the tasks know it": nothing_known,
                   "history": lambda old: storage.history_file(table("t1")).write_bytes(b"x"), "nothing": lambda old: None}
        for name, damage in damages.items():
            for other in ("t1", "t2"):      # 后面的批次有或没有这张表 / the later batches have this table or not
                with self.subTest(name, other=other), self.small_batches():
                    forget_all()
                    shutil.rmtree(storage.DATA / "reports", ignore_errors=True)
                    self.texts = dict(full)
                    first = self.done("t1")
                    self.done("t2")
                    self.assertEqual(self.gates(first, self.done(other), self.done(other)), [True] * 3)
                    old = storage.list_versions(table("t1"))[0]
                    self.texts = dict(less)
                    self.done("t1", refresh=True, by_force=True)
                    self.assertGreater(storage.list_versions(table("t1"))[0], old)
                    damage(old)
                    self.texts = dict(full)
                    # 报告在换上之前就做了，没有重做 / the report was made before that, and not again
                    with self.quiet():
                        self.assertFalse(self.report(self.done(other), "30")["gate"]["passed"])
                        self.assertFalse(self.report(self.done(other), "target")["gate"]["passed"])
                        # 换上之后重新做 / made again after that
                        again = self.done("t1")
                        self.assertEqual(self.gates(again, self.done(other), self.done(other)), [False] * 3)
                    lines = " ".join(self.rows(self.report(again))["t1"]["unexplained_diff"])
                    if name in ("list", "nothing"):     # 响应还在，照样比得出 / the responses are there, so it can still be compared
                        self.assertIn(f"'2' in {old.name}, now '--'", lines)
                    elif name == "history":
                        self.assertIn("NotReplaced: The list of versions cannot be read", self.rows(self.report(again))["t1"]["failure_reason"])
                    else:
                        self.assertRegex(lines, f"path 3:t1, version {old.name} {acceptance.NOT_COMPARED}: ")
        self.assertTrue(folder.exists())

    def test_the_version_in_use_is_lost(self):
        # 正在用的版本整个不见了，更旧的还在：不能拿更旧的顶替 / the folder of the version in use is gone, an older one does not take its place
        with self.small_batches():
            first = self.done("t1")
            self.done("t1", refresh=True)
            self.assertTrue(self.gates(first, first, first)[2])
            shutil.rmtree(storage.list_versions(table("t1"))[0])
            with self.quiet():
                self.assertEqual(self.gates(first, first, first)[1:], [False, False])

    def test_version_that_the_user_gave_up(self):
        # 用户放弃的版本仍然要比较：读得出就比，读不出就不通过，换上更新的版本以后也一样
        # a version that the user has given up is still compared; if it cannot be read the batch does not pass, also after a newer version
        with self.small_batches(), self.quiet():
            first = self.done("t1")
            self.done("t1", refresh=True)
            folder = storage.list_versions(table("t1"))[0]
            path = storage.batch_file(folder, 1)
            good = path.read_bytes()
            path.write_bytes(b"x")
            away = storage.DATA / "abandoned" / folder.parent.parent.name / "t1" / folder.name
            away.parent.mkdir(parents=True)
            shutil.move(folder, away)
            self.assertEqual(tasks.get_task(self.done("t1"))["tables"][0]["status"], tasks.REUSED)
            for again in (first, self.done("t1", refresh=True)):
                self.assertEqual(self.gates(again, again, again), [False] * 3)
                line = self.rows(self.report(again))["t1"]["unexplained_diff"]
                self.assertEqual(len(line), 1)
                self.assertRegex(line[0], f"version {folder.name} {acceptance.NOT_COMPARED}: .*the user gave it up.* can only pass after it was restored: 001.json.gz was changed")
            (away / "001.json.gz").write_bytes(good)       # 用备份恢复以后就能比较 / after it was restored it can be compared
            self.assertEqual(self.gates(again, again, again), [True] * 3)
            # 它有、现在没有的数值要列出来 / values that only it has are listed
            full = {"2025YY": "1.50", "2024YY": "2"}
            forget_all()
            shutil.rmtree(storage.DATA / "abandoned")
            self.texts = {"2025YY": "1.50"}
            first, self.texts = self.done("t1"), dict(full)
            self.done("t1", refresh=True)
            folder = storage.list_versions(table("t1"))[0]
            away = away.with_name(folder.name)
            away.parent.mkdir(parents=True)
            shutil.move(folder, away)
            self.assertEqual(len(self.rows(self.report(first))["t1"]["unexplained_diff"]), 2)

    def test_folder_of_an_older_program_before_a_good_version(self):
        # 旧程序没抓完的文件夹比现在的版本旧：说清楚怎么处理，移走以后就通过 / an unfinished folder of an older program is older than the version in use
        with self.small_batches(), self.quiet():
            self.done("t1")
            left = storage.list_versions(table("t1"))[0]
            again = self.done("t1", refresh=True)
            for name in (storage.LAST_FILE, storage.DECISION_FILE, "001.json.gz"):
                (left / name).unlink()
            shutil.rmtree(storage.DATA / "history")
            (storage.DATA / "index.db").unlink()
            tasks.change("task_tables", {"version": None}, "version = ?", left.name)
            self.assertFalse(self.gates(again, again, again)[0])
            self.assertRegex(self.rows(self.report(again))["t1"]["unexplained_diff"][0], f"version {left.name} {acceptance.NOT_COMPARED}: .*nobody knows whether it was ever finished, see the README")
            shutil.rmtree(left)
            self.assertEqual(self.gates(again, again, again), [True] * 3)

    def test_older_folder_that_was_never_finished(self):
        # 能证明从没抓完的（有“开始抓”或“被拒绝”的记录）不挡验收 / a folder with the record "started" or "refused" was never finished, so it does not matter
        for decisions in ((storage.STARTED,), (storage.STARTED, storage.REFUSED)):
            with self.subTest(decisions), self.small_batches(), self.quiet():
                forget_all()
                self.done("t1")
                left = storage.list_versions(table("t1"))[0]
                away = left.with_name("20200101_000000_000000")
                shutil.copytree(left, away)
                for name in (storage.LAST_FILE, storage.DECISION_FILE):
                    (away / name).unlink()
                for decision in decisions:
                    storage.write_decision(away, decision)
                again = self.done("t1", refresh=True)
                self.assertEqual(self.gates(again, again, again), [True] * 3)
                (away / storage.DECISION_FILE).unlink()     # 没有记录就证明不了，仍然拦住，写明文件夹 / without the record there is no proof: stopped, and the folder is named
                self.assertFalse(self.gates(again, again, again)[0])
                self.assertIn(f"what to do with archive/年度数据/t1/{away.name}", self.rows(self.report(again))["t1"]["unexplained_diff"][0])

    def test_task_that_used_the_old_file(self):
        # 任务用的是旧文件，后来抓了新版本：旧任务照样能做出报告 / the task used the old file, a new version came later: its report can still be made
        self.done("t1")
        doc = storage.load_checked(table("t1"))[0]
        forget_all()
        storage.write_file(storage.table_file(table("t1")), {k: doc[k] for k in ("database", "table", "fetched_at", "indicators", "results")})
        task_id = self.done("t1")
        self.assertIsNone(tasks.get_task(task_id)["tables"][0]["version"])
        for _ in range(2):
            row = self.rows(self.report(task_id))["t1"]
            self.assertEqual((row["completeness"], row["version_id"], row["unexplained_diff"]), ("unknown", None, []))
            self.done("t1", refresh=True)

    def test_no_older_version(self):
        # 从来没有旧版本：照常判断，报告里写明 / there never was an older version: the usual rules, and the report says it
        with self.small_batches():
            first = self.done("t1")
            row = self.rows(self.report(first))["t1"]
            self.assertEqual((row["unexplained_diff"], self.gates(first, first, first)), ([], [True] * 3))
            self.assertIn("there is no older version to compare with", row["failure_reason"])

    def quiet(self):
        return contextlib.redirect_stdout(io.StringIO())

    def test_wrong_task(self):
        with patch.object(sys, "argv", ["acceptance.py", "99", "--batch", "8"]), patch("sys.stderr"), self.assertRaises(SystemExit) as e:
            acceptance.main()
        self.assertEqual(e.exception.code, 2)

"""
Test what the pages show: numbers, original tables, plans, schedules, changes and settings. No request is sent.
测试网页显示的内容：统计、原表、方案、定时计划、变化和设置，不联网。
Run: python -m unittest
"""
import contextlib
import datetime as dt
import io
import sqlite3
import threading
from unittest.mock import patch

import acceptance
import catalog
import client
import config
import fetcher
import index
import pages
import replacing
import service
import storage
import tasks
import updates
from service import ServiceError
from settings import SettingsStore, SettingsValidationError
from tasks import DONE, FINISHED, WAITING
from test_catalog import folder, leaf
from test_fetcher import ok, reply
from test_service import FakeService
from test_storage import INDICATORS, values

NATION = "000000000000"


class FakePages(FakeService):
    """
    texts：网站现在给的数值 {期间: 原文} / the values that the website gives now
    """
    def setUp(self):
        super().setUp()
        self.texts = {"2025YY": "1.50", "2024YY": "", "2023YY": "--"}
        pages.build_rows.cache_clear()

    def table_answer(self, method, url, params=None, json=None, **_):
        table_id = params["cid"] if params else json["cid"]
        self.asked.append(table_id)
        if self.hold:
            self.hold.wait(10)
        if params:
            return ok({"list": INDICATORS, "total": 2})
        return ok([]) if table_id in self.bad else ok(values({"code": "3", "id": table_id}, "ab", self.texts))

    def fetch(self, *ids, refresh=False):
        with contextlib.redirect_stdout(io.StringIO()):
            task_id = tasks.create_task(service.resolve({"tables": [f"3:{i}" for i in ids]}), refresh)
            tasks.run_task(task_id)
        return task_id

    def new_catalog(self):
        self.request.side_effect = self.answer
        storage.save_tree(catalog.crawl_tree("3"))
        self.request.side_effect = self.table_answer


class TestOverview(FakePages):
    def test_nothing_is_not_zero(self):
        view = pages.overview()
        # 有目录、还没抓：是 0，不是“没有目录” / a catalog but no table yet: zero, not empty
        self.assertEqual((view["is_empty_catalog"], view["catalog_total"], view["collected_tables"], view["coverage_rate"]), (False, 5, 0, 0))
        self.assertIsNone(view["latest_saved_at"])
        with patch.object(catalog, "saved_tables", return_value=[]):
            view = pages.overview()
        self.assertEqual((view["is_empty_catalog"], view["coverage_rate"], view["is_empty_tasks"]), (True, None, True))

    def test_numbers(self):
        self.bad = {"t3"}
        self.fetch("t1", "t2", "t3")
        self.fetch("t1", refresh=True)
        view = pages.overview()
        # t1 有两个版本，只算一张；失败的 t3 没有保存 / t1 has two versions and counts once, t3 failed and is not saved
        self.assertEqual((view["collected_tables"], view["unknown_tables"], view["not_collected_tables"]), (2, 2, 3))
        self.assertEqual({t["table_id"]: t["version_count"] for t in view["table_statuses"]}, {"t1": 2, "t2": 1})
        self.assertEqual([(t["status"], t["total_tables"], t["progress_ratio"]) for t in view["recent_tasks"]],
                         [("completed", 1, 1), ("partial_failed", 3, 1)])
        self.assertEqual((view["error_tasks"], view["running_tasks"]), (1, 0))
        newest = storage.load_good({"code": "3", "id": "t1", "root_id": "root"})[0]["fetched_at"]
        self.assertEqual(dt.datetime.fromisoformat(view["latest_saved_at"]).replace(tzinfo=None).isoformat(), newest)
        # 坏掉的最新版本不算完整，也不算最近成功 / a broken newest version is not a success
        (storage.list_versions({"code": "3", "id": "t2"})[0] / "001.json.gz").write_bytes(b"x")
        view = pages.overview()
        self.assertEqual((view["incomplete_tables"], view["unknown_tables"]), (1, 1))


class TestTable(FakePages):
    def setUp(self):
        super().setUp()
        self.fetch("t1")
        self.version = service.list_versions("3:t1")[0]["version"]

    def test_grid(self):
        view = pages.grid("3:t1", self.version)
        self.assertEqual([(r["name"], r["unit"], r["cells"]) for r in view["rows"]],
                         [("指标a ", "万人", ["1.50", "--"]), ("指标b ", "万人", ["1.50", "--"])])
        # 2024 整列是空值，不显示但数得出来；"--" 是网站写的内容，照样显示
        # 2024 is empty: not shown, but counted. "--" was written by the website, so it is shown
        self.assertEqual((view["total_periods"], view["empty_periods"], view["area"]), (2, 1, NATION))
        self.assertEqual([r["id"] for r in pages.grid("3:t1", self.version, keyword="标B")["rows"]], ["b"])
        # 关键词的规则和逐个数值一样，数字和看到的行对得上 / the keyword works as in the other view, the numbers fit the rows
        for keyword, rows, shown, found in (("1.50", 2, ["2025YY"], 2), ("--", 2, ["2023YY"], 2), ("标b", 1, ["2025YY", "2023YY"], 2),
                                            ("2025", 2, ["2025YY"], 2), ("没有", 0, [], 0), (" ", 2, ["2025YY", "2023YY"], 4)):
            with self.subTest(keyword):
                view = pages.grid("3:t1", self.version, keyword=keyword)
                self.assertEqual((len(view["rows"]), [p["code"] for p in view["periods"]], view["found"], view["total_cells"]), (rows, shown, found, 6))
        self.assertEqual(pages.grid("3:t1", self.version, indicators=["a"], periods=["2024YY"])["periods"], [])
        for wrong in ({"area": "x"}, {"page": 0}, {"page": True}, {"page": "1"}):
            self.assertRaises(ServiceError, pages.grid, "3:t1", self.version, **wrong)

    def test_every_value(self):
        view = pages.preview("3:t1", self.version)
        self.assertEqual([(r["indicator_id"], r["period_code"], r["value"]) for r in view["rows"]],
                         [(i, p, text) for i in "ab" for p, text in self.texts.items()])
        self.assertEqual((view["rows"][0]["area_name"], view["rows"][0]["period_name"], view["source"]["database"]), ("全国", "2025年", "年度数据"))
        self.assertEqual(view["annotations"]["indicators"][0], {"name": "指标a ", "notes": ["说明a\n第二行"]})
        few = pages.preview("3:t1", self.version, periods=["2023YY"], indicators=["b"])
        self.assertEqual((few["filtered_rows"], few["total_rows"], few["rows"][0]["value"]), (1, 6, "--"))
        # 看表不联网、不写文件 / looking at a table sends nothing and writes nothing
        asked = len(self.asked)
        files = {p: p.stat().st_mtime_ns for p in (storage.DATA / "archive").rglob("*")}
        pages.preview("3:t1", self.version)
        self.assertEqual((len(self.asked), {p: p.stat().st_mtime_ns for p in (storage.DATA / "archive").rglob("*")}), (asked, files))

    def test_missing_cell_is_not_an_empty_value(self):
        view, table = pages.read_version("3:t1", self.version)
        del view["cells"]["a", NATION, "2025YY"]
        self.assertEqual([r["cells"] for r in pages.grid("3:t1", self.version)["rows"]], [[None, "--"], ["1.50", "--"]])

    def test_changed_file_is_read_again(self):
        pages.preview("3:t1", self.version)
        (storage.table_folder({"code": "3", "id": "t1"}) / self.version / "001.json.gz").write_bytes(b"x")
        with self.assertRaises(ServiceError) as e:
            pages.preview("3:t1", self.version)
        self.assertEqual(e.exception.code, "DAMAGED")

    def test_changes_between_versions(self):
        self.texts = {"2026YY": "9", "2025YY": "1.5", "2024YY": ""}
        # 现在的程序不会换上内容变少的版本，所以模拟旧程序存下的 / this program would not use a version with less, so it is one of an older program
        with patch.object(replacing, "why_not", return_value=None):
            self.fetch("t1", refresh=True)
        new = service.list_versions("3:t1")[0]["version"]
        result = pages.version_changes("3:t1", self.version, new)
        self.assertEqual(result["summary"], {"added": 2, "removed": 2, "revised": 2, "unchanged": 2})
        # "1.50" 和 "1.5" 原文不同，也要显示 / the original texts are different, so it is shown
        self.assertEqual({k: result["revised"][0][k] for k in ("indicator", "area", "period", "old_value", "new_value")},
                         {"indicator": "指标a ", "area": "全国", "period": "2025年", "old_value": "1.50", "new_value": "1.5"})
        self.assertLess(result["old"]["fetched_at"], result["new"]["fetched_at"])
        self.assertEqual(pages.preview("3:t1", self.version)["total_rows"], 6)      # 旧版本还在 / the old version is still there

    def test_table_that_is_gone_can_still_be_seen(self):
        self.site["f1"] = [x for x in self.site["f1"] if x["_id"] != "t1"]
        self.new_catalog()
        self.assertEqual(pages.saved_tables(), [{"key": "3:t1", "path": "年度数据 / 人口 / 表一", "gone": True}])
        self.assertEqual(pages.preview("3:t1", self.version)["total_rows"], 6)
        self.assertEqual(pages.overview()["collected_tables"], 0)


class TestSettings(FakePages):
    def test_used_by_the_next_task_only(self):
        saved = pages.save_settings({"request_interval_min": 3, "request_interval_max": 4, "max_retries": 5, "log_to_file": False})
        self.assertEqual((saved["request_interval_min"], saved["needs_restart"]), (3, True))      # 测试的 DATA 是临时的 / DATA is a temporary folder here
        with patch.object(client, "WAIT", (2, 5)), patch.object(client, "RETRY_WAITS", [10, 30, 60]), patch.dict(tasks.log_settings):
            self.assertEqual(client.WAIT, (2, 5))
            pages.use_settings()
            self.assertEqual((client.WAIT, client.RETRY_WAITS, tasks.log_settings["to_file"]), ((3, 4), [10, 30, 60, 60, 60], False))
        # 重新读还在，恢复默认后变回来 / still there after reading it again, and back after the reset
        self.assertEqual(SettingsStore(config.HOME / "settings.json").load().max_retries, 5)
        self.assertEqual((pages.reset_settings()["max_retries"], pages.show_settings()["language"], pages.show_settings()["default_mode"]), (3, "zh", "fill"))

    def test_running_task_keeps_its_log_settings(self):
        with patch.dict(tasks.log_settings, to_file=True):
            run = tasks.Run(1)
            tasks.log_settings["to_file"] = False
            self.assertTrue(run.log_settings["to_file"])

    def test_wrong_settings(self):
        (config.HOME / "file").write_text("x")
        for wrong in ({"request_interval_min": 1.9}, {"request_interval_max": 10**400}, {"request_interval_min": 6}, {"max_retries": 11},
                      {"max_retries": 1.5}, {"log_level": "LOUD"}, {"stop_on_access_limit": False}, {"areas": []}, {"language": "fr"},
                      {"storage_dir": ""}, {"storage_dir": "a\0b"}, {"storage_dir": str(config.HOME / "file")},
                      {"storage_dir": str(config.HOME / "file" / "inside")}, {"storage_dir": "/dev/null/x"}, {"storage_dir": 5}):
            with self.subTest(wrong):
                self.assertRaises((ServiceError, SettingsValidationError), pages.save_settings, wrong)
        self.assertFalse((config.HOME / "settings.json").exists())

    def test_new_folder_moves_nothing(self):
        self.fetch("t1")
        before = sorted(storage.DATA.rglob("*"))
        saved = pages.save_settings({"storage_dir": str(config.HOME / "new" / "place")})
        self.assertEqual(saved["folder_next"], str((config.HOME / "new" / "place").resolve()))
        self.assertEqual(sorted(p for p in storage.DATA.rglob("*") if p.name != "settings.json"), before)
        self.assertEqual(str(config.data_folder(SettingsStore(config.HOME / "no.json").load())), str(config.PROJECT / "data"))


class TestPlans(FakePages):
    def test_save_change_delete(self):
        plan = updates.save_plan("价格", {"folders": ["3:f2"], "tables": ["3:t2"]})
        self.assertEqual(plan["tables"], ["3:t2", "3:t3"])
        updates.save_plan("新名字", {"tables": ["3:t1"]}, plan["plan_id"])
        self.assertEqual([(p["name"], p["tables"], p["missing"]) for p in updates.list_plans()], [("新名字", ["3:t1"], [])])
        self.fetch("t1")
        schedule = updates.save_schedule({"name": "周", "plan_id": plan["plan_id"], "frequency": "weekly", "day_of_week": 0})
        with self.assertRaises(ServiceError) as e:
            updates.delete_plan(plan["plan_id"])
        self.assertEqual(e.exception.code, "PLAN_IN_USE")
        updates.delete_schedule(schedule["schedule_id"])
        updates.delete_plan(plan["plan_id"])
        self.assertEqual((updates.list_plans(), len(service.list_versions("3:t1"))), ([], 1))

    def test_catalog_changes(self):
        plan = updates.save_plan("我的", {"tables": ["3:t1", "3:t4"]})
        self.site["f1"] = [folder("f2", "分类"), leaf("t2", "表二"), leaf("t5", "表五")]
        self.site["root"][2] = leaf("t4", "表四新名")
        self.new_catalog()
        found = next(d for d in updates.catalog_changes() if d["code"] == "3")
        by_key = {(c["what"], c["key"]): c for c in found["changes"]}
        self.assertEqual(by_key["removed", "3:t1"]["plans"], ["我的"])
        self.assertEqual((by_key["name changed", "3:t4"]["text"], by_key["name changed", "3:t4"]["plans"]), ("表四 -> 表四新名", ["我的"]))
        self.assertEqual(by_key["added", "3:t5"]["plans"], [])
        self.assertIn(("paths changed", "3:t4"), by_key)
        shown = updates.list_plans()[0]
        self.assertEqual((shown["tables"], shown["missing"], shown["plan_id"]), (["3:t4"], ["3:t1"], plan["plan_id"]))
        # 两份目录都能查 / both catalogs can be read
        saved = updates.list_catalogs()
        self.assertEqual([(s["code"], s["tables"]) for s in saved], [("3", 4), ("3", 4)])
        self.assertIn("3:t1", {t["key"] for t in updates.read_catalog(saved[1]["file"])["tables"]})


class TestAtTheSameTime(FakePages):
    def together(self, *actions):
        """
        Run these at the same moment, return what each gave back
        让这几件事同时发生，返回各自的结果。
        """
        start, results = threading.Barrier(len(actions)), [None] * len(actions)

        def run(n):
            start.wait()
            results[n] = actions[n]()
        threads = [threading.Thread(target=run, args=(n,)) for n in range(len(actions))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    def test_no_plan_is_lost(self):
        for turn in range(5):
            self.together(*[lambda n=n: updates.save_plan(f"方案 {turn} {n}", {"tables": ["3:t1"]}) for n in range(8)])
            self.assertEqual(len(updates.list_plans()), 8 * (turn + 1))

    def test_no_setting_is_lost(self):
        for turn in range(10):
            lang, tries = ("en", 1) if turn % 2 else ("zh", 2)
            self.together(lambda: pages.save_settings({"language": lang}), lambda: pages.save_settings({"max_retries": tries}))
            saved = pages.show_settings()
            self.assertEqual((saved["language"], saved["max_retries"]), (lang, tries))


class TestWaitingWorker(FakePages):
    def test_damaged_settings(self):
        # 设置文件坏了：任务留在队伍里并写明原因，不空转；修好后自己开始
        # damaged settings: the task waits and says why, without trying thousands of times; it starts after the repair
        path = config.HOME / "settings.json"
        path.write_text("{", encoding="utf-8")
        task_id = service.submit(service.make_preview({"tables": ["3:t1"]})["preview_id"])
        tried, asked = [], len(self.asked)

        def use():
            tried.append(1)
            pages.use_settings()
        service.worker = service.Worker(use)
        self.addCleanup(service.worker.close)
        service.worker.start()
        threading.Event().wait(1)
        task = tasks.get_task(task_id)
        self.assertLessEqual(len(tried), 2)
        self.assertEqual((task["status"], len(self.asked)), (WAITING, asked))
        self.assertIn("settings.json is damaged", task["reason"])
        pages.reset_settings()
        service.worker.wake()
        self.assertIsNone(self.wait_for(task_id, FINISHED)["reason"])

    def test_conflict_is_counted_as_network(self):
        # 和数据库冲突过的文件，任务会重新抓，预检也要这样说 / a file with a conflict is fetched again, the preflight says so too
        self.texts = {f"{y}YY": "1" for y in range(1948, dt.datetime.now().year + 1)}
        self.fetch("t1")
        self.assertEqual(service.preflight({"tables": ["3:t1"]})["reusable"], 1)
        with contextlib.redirect_stdout(io.StringIO()):
            storage.keep_conflict(storage.load_checked({"code": "3", "id": "t1", "root_id": "root"})[0], "test")
        self.assertEqual(service.preflight({"tables": ["3:t1", "3:t2"]})["network"], 2)
        asked = len(self.asked)
        self.fetch("t1")
        self.assertGreater(len(self.asked), asked)
        self.assertEqual(service.preflight({"tables": ["3:t1"]})["reusable"], 1)

    def test_not_offered_is_a_number(self):
        # 网站没有提供的格子数，接口单独给出 / the number of cells that the website does not offer has its own field
        report = {"version": "v", "status": "complete", "finished": True, "reasons": [], "fetched_at": None, "batches": [],
                  "cells": {service.completeness.NOT_OFFERED: 296}}
        with patch.object(service.completeness, "check_saved", return_value=[report, {**report, "cells": {}}]):
            self.assertEqual([v["not_offered"] for v in service.list_versions("3:t1")], [296, 0])

    def test_three_kinds_of_cells_that_are_not_there(self):
        # 网站没有提供、超出声明范围、应有但缺失，三个数分开给 / three numbers, one for each kind
        kinds = service.completeness
        report = {"version": "v", "status": "unknown", "finished": True, "reasons": [], "fetched_at": None, "batches": [],
                  "cells": {kinds.NOT_OFFERED: 5, kinds.OUTSIDE: 7, kinds.NOT_KNOWN: 1, kinds.NOT_FETCHED: 2, kinds.NOT_ASKED: 4, kinds.BLANK: 9}}
        with patch.object(service.completeness, "check_saved", return_value=[report]):
            self.assertEqual([(v["not_offered"], v["outside"], v["missing"]) for v in service.list_versions("3:t1")], [(5, 7, 7)])


class TestAskedLate(FakePages):
    def test_old_yearly_table(self):
        # 旧程序没有问过 1948 年：能看，但要写明原因，预检算联网，任务真的会重抓
        # nobody asked for 1948: it can be read, the reason is shown, the preflight says network, and a task really fetches it
        years = {f"{y}YY": "1" for y in range(1949, dt.datetime.now().year + 1)}
        self.texts = years
        with patch.dict(fetcher.FIRST_YEAR, {"3": 1949}):
            self.fetch("t1")
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn, conn:
            conn.execute("PRAGMA user_version = 2")      # 索引也是旧程序建的，会自动重建 / the index is from the older program too, it is made again
        version = service.list_versions("3:t1")[0]
        self.assertEqual((version["status"], version["reasons"]), ("incomplete", [storage.LATE]))
        self.assertEqual(pages.grid("3:t1", version["version"], keyword="2025")["found"], 2)
        view = pages.overview()
        self.assertEqual((view["collected_tables"], view["complete_tables"], view["incomplete_tables"]), (1, 0, 1))
        self.assertEqual({k: service.preflight({"tables": ["3:t1"]})[k] for k in ("reusable", "network", "unknown")}, {"reusable": 0, "network": 1, "unknown": 0})
        self.texts = {**years, "1948YY": ""}
        task = tasks.get_task(self.fetch("t1"))["tables"][0]
        self.assertEqual((task["status"], task["requests"], task["complete"]), (DONE, 2, "complete"))
        self.assertEqual([v["status"] for v in service.list_versions("3:t1")], ["complete", "incomplete"])
        self.assertEqual(service.preflight({"tables": ["3:t1"]})["reusable"], 1)


class TestSchedules(FakePages):
    def setUp(self):
        super().setUp()
        self.plan = updates.save_plan("方案", {"tables": ["3:t1", "3:t2"]})
        self.clock = dt.datetime(2026, 12, 28, 0, 0, tzinfo=dt.timezone.utc)      # 星期一 / a Monday
        store = updates.ScheduleStore
        patch.object(updates, "ScheduleStore", lambda path: store(path, clock=lambda: self.clock)).start()
        patch("sys.stdout", io.StringIO()).start()

    def make(self, **more):
        return updates.save_schedule({"name": "每周", "plan_id": self.plan["plan_id"], "frequency": "weekly", "day_of_week": 1,
                                      "hour": 3, "timezone": "Asia/Shanghai", **more})

    def show(self):
        return updates.list_schedules()[0]

    def test_run_on_time_without_asking(self):
        self.make(mode="refresh")
        updates.run_due()
        self.assertEqual(tasks.list_tasks(), [])
        self.clock += dt.timedelta(days=1)
        updates.run_due()
        updates.run_due()       # 同一次只建一个任务 / one run makes one task
        self.assertEqual([(t["source"], t["name"], t["refresh"], t["total"]) for t in tasks.list_tasks()], [("schedule", "方案", 1, 2)])
        shown = self.show()
        self.assertEqual((shown["last_status"], shown["last_task"]["status"], shown["plan_name"]), ("started", WAITING, "方案"))
        self.bad = {"t2"}
        tasks.run_task(1, queued=True)
        self.assertEqual((self.show()["last_task"]["status"], self.show()["last_task"]["failed"]), (FINISHED, 1))
        # 下一周再运行一次，留下两个版本，不重复计表 / next week again: two versions, but still one table
        self.bad = set()
        self.clock += dt.timedelta(days=7)
        updates.run_due()
        tasks.run_task(2, queued=True)
        self.assertEqual([t["status"] for t in tasks.get_task(2)["tables"]], [DONE, DONE])
        self.assertEqual((len(service.list_versions("3:t1")), pages.overview()["collected_tables"]), (2, 2))

    def run_schedule(self):
        """
        Let the time come, run the task, return its first table
        到点以后运行一次，返回任务里的第一张表。
        """
        self.clock += dt.timedelta(days=7)
        updates.run_due()
        task_id = tasks.list_tasks()[0]["id"]
        tasks.run_task(task_id, queued=True)
        return tasks.get_task(task_id)["tables"][0]

    def test_new_period_and_corrected_number(self):
        # 不写方式就是重新抓取：已经抓好的表也会请求，新一期和改过的数值都能看到，旧版本还在
        # the default is to fetch again: also a table that is already good, new periods and corrected numbers are seen, the old version stays
        self.texts = {f"{y}YY": "1" for y in range(1948, dt.datetime.now().year)}
        self.fetch("t1", "t2")
        old = service.list_versions("3:t1")[0]
        self.assertEqual(old["status"], "complete")
        self.assertEqual(self.make()["mode"], "refresh")
        self.asked.clear()
        this_year, year_before = f"{dt.datetime.now().year}YY", f"{dt.datetime.now().year - 1}YY"
        self.texts = {**self.texts, this_year: "7", year_before: "1.5"}
        row = self.run_schedule()
        self.assertEqual((row["status"], row["requests"], sorted(set(self.asked))), (DONE, 2, ["t1", "t2"]))
        versions = service.list_versions("3:t1")
        self.assertEqual([(v["version"], v["status"]) for v in versions], [(row["version"], "complete"), (old["version"], "complete")])
        # 网页的“比较两个版本”里两处都看得到 / the page that compares two versions shows both
        changes = pages.version_changes("3:t1", old["version"], row["version"])
        self.assertEqual({(c["period_code"], c["value"]) for c in changes["added"]}, {(this_year, "7")})
        self.assertEqual({(c["period_code"], c["old_value"], c["new_value"]) for c in changes["revised"]}, {(year_before, "1", "1.5")})
        self.assertEqual(changes["removed"], [])
        self.assertEqual(pages.grid("3:t1", old["version"], keyword=this_year)["found"], 0)      # 旧版本没有变 / the old version is the same
        self.assertEqual(len(acceptance.compare_values({"code": "3", "id": "t1"}, row["version"])[1]), 2)     # 两个指标各改了一格 / one cell of each indicator

    def test_failed_update_keeps_the_old_version(self):
        # 请求失败，或者新内容不完整：都继续用旧版本，并写明原因；网站恢复后再抓就会重新请求
        # a failed request or an incomplete answer: the old version stays in use, with the reason; later everything is asked again
        self.texts = good = {f"{y}YY": "1" for y in range(1948, dt.datetime.now().year + 1)}
        self.fetch("t1", "t2")
        old = service.list_versions("3:t1")[0]["version"]
        self.make()
        self.bad = {"t1"}
        row = self.run_schedule()
        self.assertEqual((row["status"], row["reason"]), (tasks.FAILED, "RequestFailed: Empty response"))
        self.bad = set()
        self.texts = {p: x for p, x in good.items() if p != "2000YY"}
        for sent in (1, 2):     # 第一次接着用刚存好的指标清单，第二次全部重新请求 / first it goes on with the saved list of indicators, then it asks everything again
            row = self.run_schedule()
            self.assertEqual((row["status"], row["requests"]), (tasks.FAILED, sent))
            self.assertRegex(row["reason"], r"^NotReplaced: The new version \S+ is not used, the old one is kept: 2 old cells are missing, "
                                            r"1 whole periods are gone \(2000YY to 2000YY\): 指标a 全国 2000YY, 指标b 全国 2000YY$")
            self.assertEqual(storage.list_versions({"code": "3", "id": "t1"})[0].name, old)
            self.assertEqual(service.read_table("3:t1")["version"], old)
        self.assertEqual(service.preflight({"tables": ["3:t1"]})["reusable"], 1)
        self.texts = good
        row = self.run_schedule()
        self.assertEqual((row["status"], row["requests"]), (DONE, 2))
        self.assertGreater(row["version"], old)

    def test_old_schedule_keeps_its_mode(self):
        # 已经存好的补缺计划不会自己改，补缺也不会重抓好的表 / a saved schedule never changes by itself, and "fill" sends nothing for a good table
        self.texts = {f"{y}YY": "1" for y in range(1948, dt.datetime.now().year + 1)}
        self.fetch("t1", "t2")
        schedule = self.make(mode="fill")
        updates.save_schedule({"name": "改名"}, schedule["schedule_id"])
        self.assertEqual((self.show()["mode"], self.show()["name"]), ("fill", "改名"))
        self.assertEqual((self.run_schedule()["status"], self.show()["mode"]), (tasks.REUSED, "fill"))

    def test_crash_between_task_and_result(self):
        self.make()
        self.clock += dt.timedelta(days=1)
        with patch.object(updates.schedule_store().__class__, "record_run_result", side_effect=OSError), contextlib.suppress(OSError):
            updates.run_due()
        updates.run_due()
        self.assertEqual((len(tasks.list_tasks()), self.show()["last_task_id"]), (1, "1"))

    def test_blocked_website_stops_all_schedules(self):
        # 两个计划同时到点，第一个请求就被限制：只发 1 次，下周到点也不会恢复
        # two schedules at the same time, the first request is refused: only one is sent, and next week changes nothing
        other = updates.save_plan("方案二", {"tables": ["3:t3"]})
        self.make()
        self.make(name="另一个", plan_id=other["plan_id"])
        self.request.reset_mock(side_effect=True)
        self.request.return_value = reply({}, 429)
        service.worker.start()
        for _ in range(2):
            self.clock += dt.timedelta(days=7)
            updates.run_due()
            for _ in range(20):
                service.worker.wake()
                threading.Event().wait(0.02)
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual({t["failed"] for t in tasks.list_tasks()}, {0})
        self.assertGreaterEqual(service.show_block()["waiting"], 1)
        self.request.side_effect = self.table_answer
        service.resume(service.show_block()["time"])
        for _ in range(500):
            if not service.tasks.count_queue() and not tasks.running_in_queue():
                break
            threading.Event().wait(0.01)
        self.assertEqual({t for t in self.asked}, {"t1", "t2", "t3"})

    def test_not_together_with_a_manual_task(self):
        self.make()
        service.submit(service.make_preview({"tables": ["3:t2"]})["preview_id"])
        self.clock += dt.timedelta(days=1)
        updates.run_due()
        shown = self.show()
        self.assertEqual((len(tasks.list_tasks()), shown["last_status"]), (1, "skipped"))
        self.assertIn("already in task 1", shown["last_error"])
        self.assertGreater(shown["next_run_at"], self.clock.isoformat())

    def test_reasons(self):
        self.make()
        updates.plan_store().delete_plan(self.plan["plan_id"])
        self.clock += dt.timedelta(days=1)
        updates.run_due()
        self.assertEqual((self.show()["last_status"], tasks.list_tasks()), ("failed", []))
        self.assertIn("Plan not found", self.show()["last_error"])

    def test_part_of_the_plan_is_gone(self):
        self.make()
        self.site["f1"] = [x for x in self.site["f1"] if x["_id"] != "t1"]
        self.new_catalog()
        self.clock += dt.timedelta(days=1)
        updates.run_due()
        self.assertEqual((tasks.list_tasks()[0]["total"], self.show()["last_status"]), (1, "started"))
        self.assertIn("1 tables of the plan", self.show()["last_error"])

    def test_timer_goes_on_after_a_broken_file(self):
        self.make()
        path = config.HOME / "schedules.json"
        good = path.read_bytes()
        path.write_text("{")
        timer = updates.Timer(0.01)
        timer.start()
        self.addCleanup(timer.close)
        self.clock += dt.timedelta(days=1)
        path.with_name("good").write_bytes(good)
        path.with_name("good").replace(path)
        for _ in range(500):
            if tasks.list_tasks():
                break
            timer.closing.wait(0.01)
        self.assertEqual(len(tasks.list_tasks()), 1)


if __name__ == "__main__":
    import unittest
    unittest.main()

"""
测试 A16 核心：计划、重叠保护、目录变化、数值修订（离线，只用临时目录）
Test the A16 core: schedules, overlap guard, catalog and revision diffs (offline, temp folders only)
"""
import copy
import datetime as dt
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import schedules
from schedules import (DUPLICATE_PLAN_ACTIVE, SCHEDULE_ALREADY_RUNNING, RunOverlapGuard, ScheduleCorruptionError,
                       ScheduleNotFoundError, ScheduleStore, ScheduleValidationError, analyze_catalog_impact,
                       compute_next_run, diff_revision_values)


def at(text):
    """
    文字转时间
    Text to time
    """
    return dt.datetime.fromisoformat(text)


class StoreCase(unittest.TestCase):
    """
    带临时文件和固定时钟的基类
    Base class with a temp file and a fixed clock
    """

    def setUp(self):
        """
        2026-01-07 是周三
        2026-01-07 is a Wednesday
        """
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "sub" / "schedules.json"
        self.now = at("2026-01-07T12:00:00+08:00")
        self.store = self.open()

    def open(self):
        """
        重新打开同一文件，相当于重启
        Reopen the same file, like a restart
        """
        return ScheduleStore(self.path, clock=lambda: self.now)

    def weekly(self, **changes):
        """
        新建每周一 09:30 的计划
        Create a schedule for Mondays at 09:30
        """
        return self.store.create_schedule(**{"name": "周更", "plan_id": "p1", "frequency": "weekly",
                                             "day_of_week": 0, "hour": 9, "minute": 30, **changes})

    def assert_invalid(self, field, code, call, *args, **kwargs):
        """
        应报指定字段和错误码
        Must fail with this field and code
        """
        with self.assertRaises(ScheduleValidationError) as caught:
            call(*args, **kwargs)
        error = caught.exception
        self.assertEqual((error.field, error.code), (field, code))
        self.assertEqual(error.to_dict(), {"field": field, "code": code, "message": error.message})


class TestStore(StoreCase):
    """
    计划增删改查与持久化
    Schedule editing and persistence
    """

    def test_create_weekly(self):
        """
        每周计划：默认值、无弹窗、下次时间
        Weekly: defaults, no modal, next run
        """
        s = self.weekly()
        self.assertEqual(set(s), set(schedules.ALL_FIELDS))
        self.assertEqual((s["mode"], s["enabled"], s["timezone"]), ("refresh", True, "Asia/Shanghai"))
        self.assertIs(s["requires_modal"], False)
        self.assertIsNone(s["day_of_month"])
        self.assertEqual(s["next_run_at"], "2026-01-12T09:30:00+08:00")

    def test_create_monthly(self):
        """
        每月计划
        Monthly schedule
        """
        s = self.store.create_schedule("月更", "p1", "monthly", day_of_month=31, hour=8, mode="refresh")
        self.assertEqual((s["mode"], s["day_of_week"]), ("refresh", None))
        self.assertEqual(s["next_run_at"], "2026-01-31T08:00:00+08:00")

    def test_update(self):
        """
        周改月重排；只改名不丢已到期的运行
        Weekly to monthly moves the next run; a rename keeps an overdue run
        """
        sid = self.weekly()["schedule_id"]
        self.now = at("2026-01-12T10:00:00+08:00")
        self.assertEqual(self.store.update_schedule(sid, name="新名")["next_run_at"], "2026-01-12T09:30:00+08:00")
        s = self.store.update_schedule(sid, frequency="monthly", day_of_month=5)
        self.assertEqual((s["day_of_week"], s["next_run_at"]), (None, "2026-02-05T09:30:00+08:00"))
        self.assertEqual(self.store.get_schedule(sid), s)

    def test_disable_and_enable(self):
        """
        停用没有下次，启用从现在重排
        Disabled has no next run; enabling plans from now
        """
        sid = self.weekly()["schedule_id"]
        self.assertIsNone(self.store.update_schedule(sid, enabled=False)["next_run_at"])
        self.now = at("2026-03-04T00:00:00+08:00")
        self.assertEqual(self.open().get_due_schedules(), [])
        self.assertEqual(self.store.update_schedule(sid, enabled=True)["next_run_at"], "2026-03-09T09:30:00+08:00")

    def test_delete(self):
        """
        删除后查不到
        Gone after deletion
        """
        first, second = self.weekly(), self.weekly(name="另一个")
        self.store.delete_schedule(first["schedule_id"])
        self.assertEqual(self.store.list_schedules(), [second])
        for call in (self.store.get_schedule, self.store.delete_schedule):
            self.assertRaises(ScheduleNotFoundError, call, first["schedule_id"])

    def test_reload(self):
        """
        重启后内容一致，返回值是副本，不留临时文件
        Same after a restart, results are copies, no temp files stay
        """
        s = self.weekly()
        s = self.store.record_run_result(s["schedule_id"], "failed", "t1", "超时")
        self.assertEqual(self.open().list_schedules(), [s])
        self.store.list_schedules()[0]["name"] = "改了副本"
        self.assertEqual(self.store.get_schedule(s["schedule_id"])["name"], "周更")
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["schedules.json"])

    def test_failed_write_keeps_old_file(self):
        """
        替换失败时旧文件不变
        A failed replace leaves the old file
        """
        self.weekly()
        before = self.path.read_bytes()
        with mock.patch("schedules.os.replace", side_effect=OSError("disk")):
            self.assertRaises(OSError, self.weekly)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(list(self.path.parent.iterdir())), 1)

    def test_threads(self):
        """
        两个实例并发新建不丢计划
        Two stores creating at once lose nothing
        """
        stores = [self.store, self.open()]
        threads = [threading.Thread(target=stores[n % 2].create_schedule, args=(f"s{n}", "p", "weekly", 1))
                   for n in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(self.open().list_schedules()), 20)

    def test_validation(self):
        """
        非法参数返回字段和错误码，且不写文件
        Bad input gives the field and code, and writes nothing
        """
        cases = [
            ("name", "REQUIRED", {"name": " "}), ("plan_id", "REQUIRED", {"plan_id": None}),
            ("frequency", "INVALID_CHOICE", {"frequency": "daily"}), ("mode", "INVALID_CHOICE", {"mode": "x"}),
            ("day_of_week", "REQUIRED", {"day_of_week": None}), ("day_of_week", "OUT_OF_RANGE", {"day_of_week": 7}),
            ("day_of_month", "OUT_OF_RANGE", {"frequency": "monthly", "day_of_month": 0}),
            ("hour", "OUT_OF_RANGE", {"hour": 24}), ("hour", "INVALID_TYPE", {"hour": True}),
            ("minute", "INVALID_TYPE", {"minute": "5"}), ("enabled", "INVALID_TYPE", {"enabled": 1}),
            ("timezone", "INVALID_TIMEZONE", {"timezone": "Mars/Base"}),
            ("timezone", "INVALID_TIMEZONE", {"timezone": "+25:00"}),
        ]
        for field, code, changes in cases:
            with self.subTest(changes=changes):
                self.assert_invalid(field, code, self.weekly, **changes)
        self.assertFalse(self.path.exists())
        sid = self.weekly()["schedule_id"]
        self.assert_invalid("requires_modal", "FIELD_NOT_EDITABLE", self.store.update_schedule, sid, requires_modal=True)
        self.assert_invalid("hour", "OUT_OF_RANGE", self.store.update_schedule, sid, hour=-1)
        self.assert_invalid("now", "INVALID_DATETIME", self.store.get_due_schedules, dt.datetime(2026, 1, 1))
        self.assert_invalid("schedule_id", "SCHEDULE_NOT_FOUND", self.store.get_schedule, "none")

    def test_corruption(self):
        """
        损坏文件明确报错且不被覆盖
        Corrupt files fail clearly and are not overwritten
        """
        s = self.weekly()
        doc = {"version": 1, "schedules": [s]}
        bad = ["", "{", "[]", json.dumps({**doc, "version": 2}), json.dumps({**doc, "schedules": [s, s]}),
               json.dumps({**doc, "schedules": [{**s, "hour": 99}]}),
               json.dumps({**doc, "schedules": [{**s, "next_run_at": None}]}),
               json.dumps({**doc, "schedules": [{k: v for k, v in s.items() if k != "mode"}]})]
        for text in bad:
            with self.subTest(text=text[:40]):
                self.path.write_text(text, encoding="utf-8")
                self.assertRaises(ScheduleCorruptionError, self.open)
                self.assertRaises(ScheduleCorruptionError, self.weekly)
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)
        self.path.write_bytes(b"\xff\xfe")
        self.assertRaises(ScheduleCorruptionError, self.open)


class TestTiming(StoreCase):
    """
    下次时间与到期判断
    Next run and due checks
    """

    def test_month_end(self):
        """
        31 日在平年、闰年二月和小月取月末，之后恢复 31 日
        Day 31 uses the month end in short months, then returns to 31
        """
        rule = {"frequency": "monthly", "day_of_month": 31, "hour": 1, "minute": 0, "timezone": "Asia/Shanghai"}
        for after, expected in [("2026-01-31T01:00:00+08:00", "2026-02-28T01:00:00+08:00"),
                                ("2028-02-01T00:00:00+08:00", "2028-02-29T01:00:00+08:00"),
                                ("2026-02-28T01:00:00+08:00", "2026-03-31T01:00:00+08:00"),
                                ("2026-04-01T00:00:00+08:00", "2026-04-30T01:00:00+08:00"),
                                ("2026-12-31T01:00:00+08:00", "2027-01-31T01:00:00+08:00")]:
            self.assertEqual(compute_next_run(rule, after).isoformat(), expected)

    def test_weekly_boundary(self):
        """
        当天未到点用当天，正好到点用下周，跨时区按当地星期
        Same day before the time, next week at the time, and the local weekday counts
        """
        rule = {"frequency": "weekly", "day_of_week": 2, "hour": 12, "minute": 0, "timezone": "+08:00"}
        self.assertEqual(compute_next_run(rule, "2026-01-07T11:59:00+08:00"), at("2026-01-07T12:00:00+08:00"))
        self.assertEqual(self.store.compute_next_run(rule), at("2026-01-14T12:00:00+08:00"))
        early = {**rule, "hour": 1}
        self.assertEqual(compute_next_run(early, "2026-01-06T16:30:00+00:00"), at("2026-01-07T01:00:00+08:00"))

    def test_timezone_fallback(self):
        """
        没有时区库时上海仍可用，未知名称报错
        Shanghai works without tz data; unknown names fail
        """
        with mock.patch("schedules.zoneinfo", None):
            offset = schedules.resolve_timezone("Asia/Shanghai").utcoffset(None)
            self.assertEqual(offset, dt.timedelta(hours=8))
            self.assert_invalid("timezone", "INVALID_TIMEZONE", schedules.resolve_timezone, "Europe/Paris")

    def test_dst(self):
        """
        夏令时跳过的 02:30 顺延到 03:30
        02:30 skipped by DST moves to 03:30
        """
        try:
            schedules.resolve_timezone("America/New_York")
        except ScheduleValidationError:
            self.skipTest("没有时区库 / no tz data")
        rule = {"frequency": "weekly", "day_of_week": 6, "hour": 2, "minute": 30, "timezone": "America/New_York"}
        self.assertEqual(compute_next_run(rule, "2026-03-07T12:00:00+00:00").isoformat(), "2026-03-08T03:30:00-04:00")

    def test_due(self):
        """
        到点才到期，停用的跳过，早的在前
        Due only from the time on, disabled skipped, earliest first
        """
        late, early = self.weekly(hour=10), self.weekly()
        self.weekly(enabled=False)
        self.assertEqual(self.store.get_due_schedules("2026-01-12T09:29:59+08:00"), [])
        due = self.open().get_due_schedules("2026-01-12T02:30:00+00:00")
        self.assertEqual([s["schedule_id"] for s in due], [early["schedule_id"], late["schedule_id"]])
        self.assertTrue(all(s["requires_modal"] is False for s in due))

    def test_missed_runs_are_caught_up_once(self):
        """
        错过几周只补一次，失败原因可查，成功后清空
        Several missed weeks run once; the error is kept, then cleared by a success
        """
        sid = self.weekly()["schedule_id"]
        self.now = at("2026-02-04T00:00:00+08:00")
        self.assertEqual(len(self.store.get_due_schedules()), 1)
        s = self.store.record_run_result(sid, "failed", task_id="t1", error=OSError("网络断开"))
        self.assertEqual((s["last_status"], s["last_error"], s["last_task_id"]), ("failed", "网络断开", "t1"))
        self.assertEqual(at(s["last_run_at"]), self.now)
        self.assertEqual(s["next_run_at"], "2026-02-09T09:30:00+08:00")
        self.assertEqual(self.store.get_due_schedules(), [])
        self.assertEqual(self.store.record_run_result(sid, "succeeded", "t2")["last_error"], "")

    def test_record_twice_and_early(self):
        """
        同一次运行记两次只推进一次，提前运行不占用下次
        Recording one run twice advances once; an early run keeps the next slot
        """
        sid = self.weekly()["schedule_id"]
        early = self.store.record_run_result(sid, "succeeded", run_at="2026-01-08T00:00:00+08:00")
        self.assertEqual(early["next_run_at"], "2026-01-12T09:30:00+08:00")
        for status in ("running", "succeeded"):
            s = self.store.record_run_result(sid, status, "t1", run_at="2026-01-12T09:30:05+08:00")
            self.assertEqual((s["last_status"], s["next_run_at"]), (status, "2026-01-19T09:30:00+08:00"))


class TestOverlap(unittest.TestCase):
    """
    手动与定时的重叠保护
    Overlap between manual and scheduled runs
    """

    TABLES = [("db", "t1"), {"db_id": "db", "table_id": "t2"}]

    def setUp(self):
        """
        每次用新的保护
        A new guard each time
        """
        self.guard = RunOverlapGuard()

    def test_manual_blocks_scheduled(self):
        """
        手动运行中，同方案定时被拒，释放后可运行
        A manual run blocks the scheduled one until released
        """
        run = self.guard.try_acquire("p1", self.TABLES)
        blocked = self.guard.try_acquire("p1", self.TABLES, schedule_id="s1")
        self.assertEqual((blocked["allowed"], blocked["code"]), (False, DUPLICATE_PLAN_ACTIVE))
        self.assertEqual(blocked["active_run"]["run_id"], run["run_id"])
        self.assertEqual(blocked["active_run"]["trigger"], "manual")
        self.assertIn(run["run_id"], blocked["message"])
        self.assertTrue(self.guard.release(run["run_id"]))
        self.assertFalse(self.guard.release(run["run_id"]))
        self.assertTrue(self.guard.try_acquire("p1", self.TABLES, schedule_id="s1")["allowed"])

    def test_scheduled_blocks(self):
        """
        定时运行中，同方案手动和同计划再触发都被拒
        A scheduled run blocks a manual run of the plan and the same schedule
        """
        self.guard.try_acquire("p1", self.TABLES, schedule_id="s1")
        self.assertEqual(self.guard.try_acquire("p1")["code"], DUPLICATE_PLAN_ACTIVE)
        self.assertEqual(self.guard.try_acquire("p1", schedule_id="s2")["code"], DUPLICATE_PLAN_ACTIVE)
        # 计划改了方案也不能重复触发 / Even if the schedule now points to another plan
        self.assertEqual(self.guard.try_acquire("p2", schedule_id="s1")["code"], SCHEDULE_ALREADY_RUNNING)
        self.assertEqual(len(self.guard.active_runs()), 1)

    def test_tables(self):
        """
        清单相同算重复，部分重叠放行并列出
        The same tables are a duplicate; a partial overlap is allowed and listed
        """
        self.guard.try_acquire("p1", self.TABLES)
        self.assertEqual(self.guard.try_acquire(None, reversed(self.TABLES))["code"], DUPLICATE_PLAN_ACTIVE)
        other = self.guard.try_acquire("p2", [("db", "t2"), ("db", "t3")])
        self.assertTrue(other["allowed"])
        self.assertEqual(other["overlapping_tables"], [("db", "t2")])
        self.assertRaises(ValueError, self.guard.try_acquire, None)
        self.assertRaises(ValueError, self.guard.try_acquire, "p3", run_id=other["run_id"])

    def test_threads(self):
        """
        同时抢占只有一个成功
        Only one of many simultaneous attempts wins
        """
        results = []
        barrier = threading.Barrier(10)

        def attempt():
            """
            等齐后同时登记
            Wait for all, then register
            """
            barrier.wait()
            results.append(self.guard.try_acquire("p1")["allowed"])

        threads = [threading.Thread(target=attempt) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [False] * 9 + [True])


def table(table_id, name, path, db_id="db"):
    """
    造一条目录记录
    Make one catalog entry
    """
    return {"db_id": db_id, "table_id": table_id, "name": name, "path": path}


class TestCatalog(unittest.TestCase):
    """
    目录变化与方案影响
    Catalog changes and plan impact
    """

    def test_impact(self):
        """
        新增、下线、改名、移动，方案只标受影响的表，输入不变
        Added, removed, renamed, moved; only affected plan tables are flagged, inputs unchanged
        """
        old = [table("same", "A", "x"), table("gone", "B", "x"), table("name", "C", "x"), table("move", "D", "x"),
               table("both", "E", "x"), table("gone2", "F", "x")]
        new = [table("same", "A", "x"), table("name", "C2", "x"), table("move", "D", "y"),
               table("both", "E2", "y"), table("new", "G", "x"), table("same", "A", "x", "db2")]
        plan = [("db", t) for t in ("same", "gone", "name", "move", "both", "lost")]
        before = copy.deepcopy((old, new, plan))
        result = analyze_catalog_impact(old, new, plan)
        self.assertEqual((old, new, plan), before)
        ids = {kind: [t["table_id"] for t in items] for kind, items in result.items()}
        self.assertEqual(ids, {"added": ["new", "same"], "removed": ["gone", "gone2"], "renamed": ["both", "name"],
                               "path_changed": ["both", "move"],
                               "impacted_plan_tables": ["both", "gone", "lost", "move", "name"]})
        impact = {t["table_id"]: t for t in result["impacted_plan_tables"]}
        self.assertEqual({k: t["changes"] for k, t in impact.items()},
                         {"both": ["renamed", "path_changed"], "gone": ["removed"], "lost": ["not_in_catalog"],
                          "move": ["path_changed"], "name": ["renamed"]})
        self.assertEqual((impact["gone"]["old"]["name"], impact["gone"]["new"]), ("B", None))
        renamed = result["renamed"][1]
        self.assertEqual((renamed["old_name"], renamed["new_name"]), ("C", "C2"))
        moved = result["path_changed"][1]
        self.assertEqual((moved["old_path"], moved["new_path"]), ("x", "y"))

    def test_several_paths(self):
        """
        一表多路径只算一张，顺序不同不算变化，少一处算变化
        A table with several paths is one table; order does not matter, losing a path does
        """
        old = [table("t", "A", "x"), table("t", "A", "y")]
        self.assertFalse(any(analyze_catalog_impact(old, old[::-1], old).values()))
        moved = analyze_catalog_impact(old, old[1:], old)["path_changed"]
        self.assertEqual([(t["old_paths"], t["new_paths"]) for t in moved], [(["x", "y"], ["y"])])

    def test_optional_fields(self):
        """
        缺名称和路径不误报，缺编号报错
        Missing names and paths are not changes; missing ids fail
        """
        self.assertFalse(any(analyze_catalog_impact([("db", "t")], [table("t", "A", "x")], [("db", "t")]).values()))
        self.assertRaises(ValueError, analyze_catalog_impact, [{"db_id": "db"}], [], [])


def record(period, value, indicator="i1", area="000000"):
    """
    造一条原始值
    Make one raw value
    """
    return {"indicator_id": indicator, "area_code": area, "period_code": period, "value": value}


class TestRevision(unittest.TestCase):
    """
    两个版本的数值比较
    Values of two versions
    """

    def test_diff(self):
        """
        新增、消失、改值分开列出，输入不变
        Added, removed and revised are separate, inputs unchanged
        """
        old = [record("2023", "1.0"), record("2024", "2"), record("2022", "9"), record("2021", "")]
        new = [record("2025", "3"), record("2024", "2.5"), record("2023", "1.0"), record("2021", "0")]
        before = copy.deepcopy((old, new))
        result = diff_revision_values(old, new)
        self.assertEqual((old, new), before)
        self.assertEqual(result["added_cells"], [record("2025", "3")])
        self.assertEqual(result["removed_cells"], [record("2022", "9")])
        key = {"indicator_id": "i1", "area_code": "000000"}
        # 空格变成 0 也是修订 / A blank that becomes 0 is a revision too
        self.assertEqual(result["revised_cells"], [
            {**key, "period_code": "2021", "old_value": "", "new_value": "0"},
            {**key, "period_code": "2024", "old_value": "2", "new_value": "2.5"}])
        self.assertEqual(result["summary"], {"added": 1, "removed": 1, "revised": 2, "unchanged": 1})

    def test_same_and_bad(self):
        """
        相同版本无差异，键冲突或缺字段报错
        No difference for equal versions; conflicts and missing fields fail
        """
        rows = [record("2024", float("nan")), record("2024", "1", area="110000")]
        self.assertEqual(diff_revision_values(rows, copy.deepcopy(rows))["summary"],
                         {"added": 0, "removed": 0, "revised": 0, "unchanged": 2})
        self.assertRaises(ValueError, diff_revision_values, [record("2024", "1"), record("2024", "2")], [])
        self.assertRaises(ValueError, diff_revision_values, [], [{"value": "1"}])


if __name__ == "__main__":
    unittest.main()

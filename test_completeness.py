"""
Test the check for complete tables. No request is sent.
测试完整性检查，不联网。
Run: python -m unittest
"""
import contextlib
import io
import json
import sqlite3
import unittest
from collections import Counter
from datetime import datetime
from unittest.mock import patch

import client
import completeness
import fetcher
import index
import lock
import replacing
import main
import storage
import tasks
from completeness import BLANK, COMPLETE, INCOMPLETE, NOT_ASKED, NOT_DUE, NOT_FETCHED, NOT_KNOWN, NOT_OFFERED, OUTSIDE, UNKNOWN, VALUE
from config import PROVINCES
from fetcher import all_periods
from test_fetcher import NATIONAL, PROVINCE, forget, save_old
from test_samples import READY, TABLES
from test_storage import INDICATORS, FakeTables, text_of, values

BAD_DATES = ("not-a-date", "2020/01/01", "2020-13-01", " ", "0001-01-01 00:00:00", 12345, 0, True, ["2020-01-01"])
NOW = "2026-05-10T12:00:00"         # 假设的抓取时间 / the time of fetching in these tests
YEARS = all_periods("3", 2026)
EVIDENCE = storage.DATA / "evidence" / "early_periods"


def all_years(**texts):
    """1948 到 2026 每年都有一格，没写的是空的 / one cell for every year, empty if not given"""
    return {p: texts.get(p, "") for p in reversed(YEARS)}


def cells(table, texts, indicator=None, change=lambda batch: batch):
    """检查一个指标的格子 / check the cells of one indicator"""
    batch = change(values(table, "a", texts))
    return completeness.check_cells(table, [{**INDICATORS[0], **(indicator or {})}], batch, NOW)


class TestCells(unittest.TestCase):
    def test_empty_cells_from_the_source(self):
        # 网站明确返回了空值和 --，都有交代 / empty values and -- are clear answers from the website
        counts, unknown = cells(NATIONAL, all_years(**{"2025YY": "1", "2024YY": "--"}))
        self.assertEqual((counts, unknown), ({VALUE: 1, BLANK: 78}, []))

    def test_lost_periods(self):
        # 中间和最后少了期间：说不清原因。今年还没结束，不算缺 / lost years are not known, this year is not over yet
        texts = all_years(**{"2025YY": "1", "1949YY": "1"})
        for p in ("2000YY", "2025YY", "2026YY"):
            del texts[p]
        counts, unknown = cells(NATIONAL, texts)
        self.assertEqual(counts, {VALUE: 1, BLANK: 75, NOT_KNOWN: 2, NOT_DUE: 1})
        self.assertEqual([x[1:] for x in unknown], [("2000YY", 1, "not in the response"), ("2025YY", 1, "not in the response")])

    def test_periods_before_the_first_one(self):
        months = {"202604MM": "1", "202603MM": "1"}
        before = len(all_periods("1", 2025)) + 2
        table = {**NATIONAL, "code": "1"}
        # 返回的第一期就有内容：更早有没有说不清 / the first period has content: nobody knows what was before
        self.assertEqual(cells(table, months)[0], {VALUE: 2, NOT_KNOWN: before, NOT_DUE: 1})
        # 第一期是空的也证明不了更早的 / an empty first period does not prove anything about the time before
        self.assertEqual(cells(table, {**months, "202602MM": ""})[0], {VALUE: 2, BLANK: 1, NOT_KNOWN: before - 1, NOT_DUE: 1})
        # 网站写了开始时间 / the website wrote the start
        start = {"daterange_sdate": "2026-02-01 00:00:00"}
        self.assertEqual(cells(table, months, start)[0], {VALUE: 2, NOT_KNOWN: 1, OUTSIDE: before - 1, NOT_DUE: 1})
        # 开始之后缺的几年，不会因为第一期是空的就算没开始 / years lost after the start stay unknown
        self.assertEqual(cells(NATIONAL, {"2025YY": "1", "2024YY": ""}, {"daterange_sdate": "2020-01-01 00:00:00"})[0][NOT_KNOWN], 4)
        # 写了结束时间 / and the end
        end = {"daterange_sdate": "2026-01-01 00:00:00", "daterange_edate": "2026-02-28 00:00:00"}
        counts, unknown = cells(table, {"202601MM": "1", "202602MM": "1"}, end)
        self.assertEqual(counts, {VALUE: 2, OUTSIDE: before - 2, NOT_KNOWN: 2, NOT_DUE: 1})
        self.assertEqual({x[3] for x in unknown}, {completeness.LAST_YEAR})

    def test_end_is_only_a_year(self):
        # 网站写 2025-01-01，意思是 2025 年：这一年缺的月份、季度说不清，以后的才算停更
        # the website writes 2025-01-01 and means the year: a lost month or quarter of this year is not known, only later ones are after the end
        for code, last, lost in (("1", "202512MM", ["202502MM", "202511MM", "202512MM"]), ("2", "202504SS", ["202502SS", "202504SS"])):
            table = {**NATIONAL, "code": code}
            dates = {"daterange_sdate": "2024-01-01 00:00:00", "daterange_edate": "2025-01-01 00:00:00"}
            full = {p: "1" for p in all_periods(code, 2025) if p >= "2024"}
            after = len([p for p in all_periods(code, 2026) if last < p <= completeness.period_of(code, datetime.fromisoformat(NOW))])
            with self.subTest(code):
                counts, unknown = cells(table, full, dates)
                self.assertEqual((unknown, NOT_KNOWN in counts), ([], False))
                self.assertEqual(counts[OUTSIDE], len([p for p in all_periods(code, 2023)]) + after)
                counts, unknown = cells(table, {p: x for p, x in full.items() if p not in lost}, dates)
                self.assertEqual([x[1:] for x in unknown], [(p, 1, completeness.LAST_YEAR) for p in lost])
                self.assertEqual(counts[OUTSIDE], len([p for p in all_periods(code, 2023)]) + after)
                # 结束那年的第一期本来就在范围里，缺了是普通的缺 / the first period of this year was always inside
                first = next(p for p in full if p[:4] == "2025" and p[4:6] == "01")
                self.assertEqual(cells(table, {p: x for p, x in full.items() if p != first}, dates)[1][0][3], completeness.LOST)

    def test_dates_that_cannot_be_read(self):
        # 日期读不懂：不能抛错，也不能拿它当依据，缺的格子写明是哪个指标、原文是什么
        # a date that cannot be read is no error and proves nothing, a lost cell names the indicator and what was written
        table = {**NATIONAL, "code": "1"}
        months = {"202604MM": "1", "202603MM": "1"}
        nothing = cells(table, months)
        for field, name in (("daterange_sdate", "start"), ("daterange_edate", "end")):
            for wrong in BAD_DATES:
                with self.subTest(field, wrong=wrong):
                    counts, unknown = cells(table, months, {field: wrong})
                    self.assertEqual(counts, nothing[0])
                    text = f"the {name} date of indicator 指标a (a) cannot be read: {json.dumps(wrong, ensure_ascii=False)}"
                    self.assertEqual({x[3] for x in unknown}, {text})
                    self.assertEqual(completeness.unreadable_dates([{**INDICATORS[0], field: wrong}]), [text])
            # 没写日期的照旧，写法不同但读得懂的也照旧 / nothing written and other good dates: as before
            for fine in (None, "", "2026-01-01", "20260101", "2026-01-01T12:30:00"):
                self.assertEqual(completeness.unreadable_dates([{**INDICATORS[0], field: fine}]), [])
            self.assertEqual(cells(table, months, {field: None}), nothing)
            self.assertEqual(cells(table, months, {field: ""}), nothing)
        # 另一个日期读得懂，照样有用 / the other date still counts
        counts, _ = cells(table, months, {"daterange_sdate": "2026-02-01 00:00:00", "daterange_edate": "2020/01/01"})
        self.assertEqual((counts[NOT_KNOWN], counts[OUTSIDE]), (1, len(all_periods("1", 2025)) + 1))

    def test_lost_areas(self):
        def change(batch):
            del batch[0]["values"][0]                   # 少一个省 / one province is lost
            del batch[0]["values"][0]["areaCode"]       # 空值没有写地区 / an empty value without area
            return batch
        texts = {"202604MM": "", "202603MM": "1"}
        start = {"daterange_sdate": "2026-03-01 00:00:00"}
        counts, unknown = cells(PROVINCE, texts, start, change)
        self.assertEqual((counts[VALUE], counts[BLANK], counts[NOT_KNOWN]), (31, 29, 2))
        self.assertEqual({x[3] for x in unknown}, {"empty, but the area is not written"})

    def test_the_same_cell_twice(self):
        # 内容相同也算说不清 / the same cell twice is not clear, even with the same content
        def cell(text):
            def change(batch):
                batch[0]["values"].append({**batch[0]["values"][0], "value": text})
                return batch
            return change

        def twice(batch):
            return [*batch, {**batch[0], "values": []}]
        for change in (cell(""), cell("1"), twice):
            for text in ("", "1"):
                counts, unknown = cells(NATIONAL, all_years(**{"2026YY": text}), change=change)
                self.assertEqual((counts[NOT_KNOWN], unknown[0][3]), (1, "more than once in the response"))

    def test_period_of(self):
        day = datetime(2026, 5, 10)
        self.assertEqual([completeness.period_of(c, day) for c in "321654"],
                         ["2026YY", "202602SS", "202605MM"] * 2)


class TestMissing(unittest.TestCase):
    """
    The list for missing_parts in the database. 给数据库 missing_parts 用的清单。
    """
    def doc(self, *batches, table=NATIONAL, more=None, time="2025-06-01T00:00:00"):
        """batches: 每个响应的 {期间: 原文} / the texts of each response"""
        ids = "ab"[:max(len(batches), 1)]
        return {"table": table, "fetched_at": time, "indicators": [{**INDICATORS[0], "_id": i, **(more or {})} for i in ids],
                "results": [values(table, i, texts) for i, texts in zip(ids, batches)]}

    def missing(self, *batches, start="2021", **more):
        """只看 start 以后的 / only what is after start"""
        doc = self.doc(*batches, more={"daterange_sdate": f"{start}-01-01 00:00:00"}, **more)
        with patch.object(completeness, "split_indicators", side_effect=lambda table, x: [[i] for i in x]):
            return [(p, i) for p, i, _, kind in completeness.find_missing(doc) if kind == NOT_KNOWN]

    def test_lost_periods(self):
        y21, y22, y23, y24, y25 = ({f"{y}YY": "1"} for y in range(2021, 2026))
        self.assertEqual(self.missing({**y25, **y24, **y23}, start="2023"), [])
        self.assertEqual(self.missing({**y25, **y22}, start="2022"), [("2023YY", "a"), ("2024YY", "a")])
        self.assertEqual(self.missing({**y25, "2024YY": "", **y23}, start="2023"), [])            # 网站明确给了空值 / the website said that it is empty
        # 第二个响应少了较早的一期 / the second response has lost an earlier period
        self.assertEqual(self.missing({**y25, **y24}, y25, start="2024"), [("2024YY", "b")])
        # 网站没有写开始时间：更早的也不能悄悄放过 / the website wrote no start: earlier ones are listed too
        doc = self.doc({**y25, **y24})
        self.assertEqual(len(completeness.find_missing(doc)), 2024 - 1948)
        # 期间在、里面什么都没有，也算缺 / the period is there, but nothing is in it
        doc = self.doc({**y25, **y24, **y21}, more={"daterange_sdate": "2021-01-01 00:00:00"})
        doc["results"][0] += [{"code": "2023YY", "values": []}, {"code": "2022YY", "values": []}]
        self.assertEqual([x[0] for x in completeness.find_missing(doc)], ["2022YY", "2023YY"])

    def test_lost_areas(self):
        # 4 月是抓取时最后结束的一期 / April was the last month that was over when it was fetched
        doc = self.doc({p: "1" for p in ("202503MM", "202504MM")}, table=PROVINCE, more={"daterange_sdate": "2025-03-01 00:00:00"}, time="2025-05-10T00:00:00")
        self.assertEqual({(x[0], x[3]) for x in completeness.find_missing(doc)}, {("202505MM", NOT_DUE)})
        rows = doc["results"][0][1]["values"]
        del rows[1:]                # 只返回 1 个省 / only one province
        lost = [x for x in completeness.find_missing(doc) if x[3] == NOT_KNOWN]
        self.assertEqual((len(lost), {x[0] for x in lost}), (30, {"202504MM"}))
        self.assertEqual(completeness.describe_missing(doc, lost), ["202504MM a (1 of 31 areas)"])

    def test_every_response_has_its_own_time(self):
        # 抓到一半跨了月：前一个响应抓取时 5 月还没结束，后一个抓取时已经结束
        # a new month begins while a table is fetched: May was not over for the first response, but it was over for the second
        month = {"202504MM": "1"}
        doc = self.doc(month, month, table={**NATIONAL, "code": "1"}, more={"daterange_sdate": "2025-04-01 00:00:00"}, time="2025-06-01T00:00:01")
        doc["times"] = ["2025-05-31T23:59:59", "2025-06-01T00:00:01"]
        with patch.object(completeness, "split_indicators", side_effect=lambda table, x: [[i] for i in x]):
            found = completeness.find_missing(doc)
        self.assertEqual([(p, i, kind) for p, i, _, kind in found], [("202505MM", "a", NOT_DUE), ("202505MM", "b", NOT_KNOWN), ("202506MM", "b", NOT_DUE)])

    @unittest.skipUnless(READY, "the 8 sample files are not in data/")
    def test_same_as_the_check(self):
        # 真实的表：入库清单里的每一格，在完整性检查里是同一种说法 / real tables: every listed cell has the same kind in the check
        for table in TABLES:
            with self.subTest(table["path"]):
                doc = storage.load(table)
                listed = Counter(kind for *_, kind in completeness.find_missing(doc))
                cells_now = completeness.in_use(completeness.check_saved(table))["cells"]
                self.assertEqual(listed[NOT_KNOWN], cells_now.get(NOT_KNOWN, 0))
                self.assertLessEqual(listed[OUTSIDE], cells_now.get(OUTSIDE, 0))
                self.assertNotIn(NOT_OFFERED, listed)


class TestFirstYear(FakeTables):
    """
    The yearly databases begin in 1948. An older program asked only from 1949 on.
    年度库从 1948 年开始，旧程序只从 1949 年开始请求。
    """
    def setUp(self):
        super().setUp()
        self.texts = {p: "1" for p in all_periods("3", datetime.now().year)}

    def old_collect(self):
        with patch.dict(fetcher.FIRST_YEAR, {"3": 1949}):
            del self.texts["1948YY"]
            folder = self.collect()
            self.assertEqual(self.report(folder)["status"], COMPLETE)       # 按旧规则是完整的 / complete with the old rule
        with contextlib.closing(sqlite3.connect(index.index_file())) as conn, conn:
            conn.execute("PRAGMA user_version = 2")      # 索引也是旧程序建的，会自动重建 / the index is from the older program too, it is made again
        self.texts["1948YY"] = ""
        return folder

    def report(self, folder):
        return completeness.check_version(NATIONAL, folder)

    def test_what_is_asked(self):
        first = {code: fetcher.period_range(code, 2026) for code in "361524"}
        self.assertEqual(first, {"3": "1948YY-2026YY", "6": "1948YY-2026YY", "1": "194901MM-202612MM", "4": "194901MM-202612MM",
                                 "2": "194901SS-202604SS", "5": "194901SS-202604SS"})
        self.collect()
        self.assertTrue(self.sent[1][2]["json"]["dts"][0].startswith("1948YY-"))

    def test_old_version_must_be_fetched_again(self):
        folder = self.old_collect()
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        report = self.report(folder)
        self.assertEqual((report["status"], report["reasons"]), (INCOMPLETE, [storage.LATE]))
        self.assertEqual([b["state"] for b in report["batches"]], ["good", "late"])
        self.assertEqual((report["cells"][NOT_ASKED], report["cells"].get(NOT_KNOWN)), (2, None))
        # 不是坏文件：照样能读，索引里也没有问题 / not a bad file: it can be read, and the index has no problem with it
        self.assertIsNone(storage.file_problem(NATIONAL))
        self.assertEqual(storage.load_good(NATIONAL)[0]["version"], folder.name)
        with contextlib.closing(index.open_index()) as conn:
            row = index.table_status(conn, NATIONAL)
        self.assertEqual((row["problem"], row["status"], row["reasons"]), (None, INCOMPLETE, storage.LATE))
        self.assertEqual(main.find_unfinished([NATIONAL], 1, lambda doc: True), [NATIONAL])
        # 不用强刷也会整张重抓，旧版本一个字节都不变 / fetched again without "refresh", and the old version stays as it is
        new = self.collect()
        self.assertEqual((len(self.sent), self.report(new)["status"]), (2, COMPLETE))
        self.assertGreater(new.name, folder.name)
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
        self.assertEqual(main.find_unfinished([NATIONAL], 1, lambda doc: True), [])
        self.collect()
        self.assertEqual(self.sent, [])

    def test_old_version_that_was_not_finished(self):
        folder = self.old_collect()
        (folder / storage.LAST_FILE).unlink()
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        # 旧程序没有写过“开始抓”，分不清是没抓完还是丢了文件：不接着用，也不换 / nobody knows whether it was never finished or lost a file
        (folder / storage.DECISION_FILE).unlink()
        del before[storage.DECISION_FILE]
        storage.history_file(NATIONAL).unlink()
        self.sent.clear()
        with self.assertRaisesRegex(tasks.NotReplaced, f"{folder.name} in use cannot be read, .* version.json.gz is missing"):
            tasks.get_doc(NATIONAL)
        self.assertEqual(self.sent, [])
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_only_this_old_range_is_known(self):
        # 只认旧程序的 1949 年，别的范围仍然不对；季度和月度没有变 / only 1949 is known as the old range
        folder = self.old_collect()
        record = storage.read_file(storage.batch_file(folder, 1))
        ask = record["request"]["json"]
        year = ask["dts"][0][7:]
        for dts, late in ((["1949YY-" + year], True), (["1948YY-" + year], False)):
            ask["dts"] = dts
            storage.check_request(NATIONAL, INDICATORS, 1, record)
            self.assertEqual(storage.asked_late(NATIONAL, record), late)
        for dts in (["1950YY-" + year], ["1947YY-" + year], ["1949YY-1990YY"], []):
            ask["dts"] = dts
            self.assertRaises(ValueError, storage.check_request, NATIONAL, INDICATORS, 1, record)
        self.collect(PROVINCE)
        self.assertNotIn("late", [b["state"] for b in completeness.check_version(PROVINCE, storage.list_versions(PROVINCE)[0])["batches"]])

    def test_the_first_period_must_be_the_first_of_the_website(self):
        # 问了 1948 年：从 1948 年开始才算完整；从 1949 年开始返回，说不清是没有还是被截断
        # asked from 1948: complete only if it begins there. If it begins in 1949, nobody knows whether it was cut off
        report = self.report(self.collect())
        self.assertEqual((report["status"], report["cells"].get(NOT_OFFERED)), (COMPLETE, None))
        forget(NATIONAL)
        del self.texts["1948YY"]
        report = self.report(self.collect())
        self.assertEqual((report["status"], report["cells"][NOT_KNOWN], report["cells"].get(NOT_OFFERED)), (UNKNOWN, 2, None))
        forget(NATIONAL)
        self.texts["1947YY"] = ""
        with self.assertRaisesRegex(client.RequestFailed, "Wrong period code: 1947YY"):
            self.collect()

    def test_evidence_of_the_website(self):
        # 从 1900 年开始问，4 张年度表都从 1948 年列起，那一年全是空的 / asked from 1900 on, all 4 tables begin in 1948, which is empty
        files = [p for n in ("027", "030", "031", "032", "033") for p in (EVIDENCE.glob(f"{n}_*") if EVIDENCE.exists() else [])]
        if len(files) != 5:
            self.skipTest("the evidence files are not in data/")
        for path in files:
            with self.subTest(path.name):
                record = storage.read_file(path)
                ask, data = record["request"]["json"], json.loads(record["response"])["data"]
                first = min(data, key=lambda p: p["code"])
                self.assertEqual(first["code"], completeness.FIRST_OFFERED["6" if path.name.startswith("033") else "3"])
                self.assertLess(ask["dts"][0][:4], "1948")
                got = {(v["_id"], fetcher.get_area(v)) for v in first["values"]}
                self.assertEqual(got, {(i, a["value"]) for i in ask["indicatorIds"] for a in ask["das"]})
                self.assertEqual({v["value"] for v in first["values"]}, {""})


class TestNotLess(FakeTables):
    """
    A new version must not have less than the one in use, whatever the status of that one is
    新版本不能比正在用的少，不管正在用的结论是什么。
    """
    def setUp(self):
        super().setUp()
        self.full = {p: "1" for p in all_periods("3", datetime.now().year)}
        self.texts = dict(self.full)
        self.cut = {p: self.full[p] for p in ("2025YY", "2024YY")}

    def refresh(self, table=NATIONAL):
        self.sent.clear()
        return tasks.get_doc(table, True)["version"]

    def refused(self, version, table=NATIONAL, reason="old cells are missing", refresh=True, first=2):
        """
        The new version is refused, also when it is tried again, and everything is asked again every time
        新版本换不上去，再试也一样，而且每次都重新请求。first 是第一次发几个请求。
        """
        for sent in (first, 2):
            self.sent.clear()
            with self.assertRaisesRegex(tasks.NotReplaced, reason) as e:
                tasks.get_doc(table, refresh)
            self.assertEqual(len(self.sent), sent)
            self.assertEqual(storage.load_good(table)[0]["version"], version)
            kept = storage.all_versions(table)[0]
            self.assertIn(kept.name, str(e.exception))      # 没换上的原文还在，原因里写明是哪一份 / the refused one is kept and named
            self.assertTrue((kept / "001.json.gz").exists())
            self.assertNotEqual(kept.name, version)

    def test_every_status_of_the_old_version(self):
        gap = {p: x for p, x in self.full.items() if p != "2000YY"}
        for status, old in ((COMPLETE, self.full), (UNKNOWN, gap)):
            with self.subTest(status):
                forget(NATIONAL)
                self.texts = dict(old)
                folder = self.collect()
                before = {p.name: p.read_bytes() for p in folder.iterdir()}
                self.assertEqual(completeness.check_version(NATIONAL, folder)["status"], status)
                self.texts = dict(self.cut)
                self.refused(folder.name, reason=f"{(len(old) - 2) * 2} old cells are missing, {len(old) - 2} whole periods are gone "
                                                 rf"\(1948YY to {max(set(old) - set(self.cut))}\): 指标a 全国 .* and {(len(old) - 2) * 2 - 10} more$")
                # 网站恢复后，重新请求并换上 / the website is fine again: everything is asked again and used
                self.texts = dict(self.full)
                self.assertGreater(self.refresh(), folder.name)
                self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)

    def test_old_version_without_1948(self):
        # 旧程序的版本：补缺和强刷都一样，内容少了不换，齐全就换 / filling and refreshing are the same here
        with patch.dict(fetcher.FIRST_YEAR, {"3": 1949}):
            del self.texts["1948YY"]
            folder = self.collect()
        self.assertEqual(completeness.check_version(NATIONAL, folder)["status"], INCOMPLETE)
        for refresh in (False, True):
            self.texts = dict(self.cut)
            self.refused(folder.name, refresh=refresh)
        self.texts = {**self.full, "1948YY": "", "2000YY": "5"}     # 有 1948 年，还改了一个数值 / with 1948 and a corrected number
        self.assertGreater(self.collect().name, folder.name)
        self.assertEqual(self.report_status(), COMPLETE)

    def report_status(self):
        return completeness.check_version(NATIONAL, storage.list_versions(NATIONAL)[0])["status"]

    def test_catalog_changed_or_newest_damaged(self):
        for case in ("root", "damaged"):
            with self.subTest(case):
                forget(NATIONAL)
                self.texts = dict(self.full)
                folder, table = self.collect(), NATIONAL
                self.texts = dict(self.cut)
                if case == "root":
                    table = {**NATIONAL, "root_id": "another"}
                    self.refused(folder.name, table)
                    continue
                # 先被拒绝一次，再出现一个完成但损坏的版本：都不能不发请求就换上被拒的
                # refused once, then a finished version that is damaged: the refused one must not be used without a request
                self.texts = dict(self.full)
                newest = self.refresh()
                (storage.table_folder(NATIONAL) / newest / "001.json.gz").write_bytes(b"broken")
                self.assertEqual(storage.load_good(NATIONAL)[0]["version"], folder.name)
                for texts in (self.cut, self.full):     # 网站给得全也不换，因为没法比较 / also with a full answer, because nothing can be compared
                    for refresh in (False, True):
                        self.texts = dict(texts)
                        self.sent.clear()
                        with self.assertRaisesRegex(tasks.NotReplaced, f"version {newest} in use cannot be read, .* 001.json.gz was changed"):
                            tasks.get_doc(NATIONAL, refresh)
                        self.assertEqual((self.sent, storage.list_versions(NATIONAL)[0].name), ([], newest))

    def test_refused_folder_then_the_version_in_use_breaks(self):
        self.collect()
        second = self.refresh()
        self.texts = dict(self.cut)
        self.assertRaises(tasks.NotReplaced, self.refresh)
        refused = storage.all_versions(NATIONAL)[0]
        path = storage.table_folder(NATIONAL) / second / "001.json.gz"
        good = path.read_bytes()
        path.write_bytes(b"broken")
        self.assertRaises(tasks.NotReplaced, tasks.get_doc, NATIONAL)
        # 恢复了文件、网站也恢复了：重新请求，不拿被拒绝的凑数 / file and website are fine again: everything is asked again, the refused one is not used
        path.write_bytes(good)
        self.texts = dict(self.full)
        self.assertGreater(self.refresh(), refused.name)
        self.assertEqual((len(self.sent), storage.was_finished(refused)), (2, False))

    def test_one_cell_or_one_area(self):
        real, drop = self.answer, []

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            data = client.read_response(r.text)
            if not params:
                for p in data:
                    p["values"] = [v for v in p["values"] if (v["_id"], fetcher.get_area(v), p["code"]) not in drop]
                r._content = text_of(data).encode()
            return r
        self.request.side_effect = answer
        tasks.get_doc(PROVINCE)
        old = storage.list_versions(PROVINCE)[0].name
        drop.append(("b", PROVINCES[0]["value"], "202512MM"))       # 这一格是空值，也不能少 / this cell is empty, it still has to be there
        with self.assertRaisesRegex(tasks.NotReplaced, "1 old cells are missing: 指标b 北京市 202512MM$"):
            tasks.get_doc(PROVINCE, True)
        self.assertEqual(storage.load_good(PROVINCE)[0]["version"], old)

    def test_changes_that_are_fine(self):
        # 改数值、空值变成数值、多一期，都能换上 / corrected numbers, empty cells that get a number, and a new period
        self.texts = {**{p: x for p, x in self.full.items() if p != max(self.full)}, "1950YY": ""}
        before = self.collect().name
        for change in ({"2000YY": "2"}, {"1950YY": "7"}, {max(self.full): "3"}):
            self.texts.update(change)
            after = self.refresh()
            self.assertGreater(after, before)
            before = after

    def test_number_that_became_empty_or_text(self):
        # 格子还在，数值变成空值、-- 或文字，也是变少，不换；和不见的格子分开写 / the cell is there, but its number is gone: this is less too
        before = self.collect().name
        for now in ("", "--", "……", "暂无"):
            with self.subTest(now):
                self.texts = {**self.full, "2000YY": now}
                self.refused(before, reason="is not used, the old one is kept: 2 values are empty or text now: 指标a 全国 2000YY, 指标b 全国 2000YY$")
        self.texts = {p: x for p, x in self.full.items() if p != "1999YY"} | {"2000YY": "--"}
        self.refused(before, reason=r"2 old cells are missing, 1 whole periods are gone \(1999YY to 1999YY\), 2 values are empty or text now: 指标a 全国 1999YY, ")

    def test_empty_values_with_and_without_an_area(self):
        # 网站有时不给空值写地区：个数一样就没有变少，少了几个就列几个 / empty values sometimes have no area: only their number counts
        def content(*values):
            return {"indicators": [{"_id": "a", "i_showname": "x"}], "results": [[{"code": "2025YY", "values": [
                {"_id": "a", "value": v, **({"da": area} if area else {})} for area, v in values]}]]}
        one, two, three = (p["value"] for p in PROVINCES[:3])
        old = content((one, "1"), (two, ""), (None, ""), (None, ""))
        for new, gone in ((content((one, "1"), (None, ""), (None, ""), (None, "")), []),
                          (content((one, "1"), (two, ""), (three, ""), (None, "")), []),
                          (content((one, "1"), (two, ""), (None, "")), [None]),
                          (content((one, "1"), (None, "")), [None, two]),
                          (content((None, ""), (two, ""), (None, ""), (None, "")), [one]),
                          (content((two, ""), (None, ""), (None, "")), [one])):
            found = replacing.find_lost(old, new["results"])
            self.assertEqual(sorted((c[1] for c in found["gone"]), key=str), sorted(gone, key=str), new)

    def test_many_refused_tables_do_not_stop_everything(self):
        # 6 张表内容变少：各自失败并写明原因，不算网络故障；真正的失败仍然会停下
        # six tables with less: each one fails with its reason, it is no network problem. Real failures still stop everything
        some = [{**NATIONAL, "id": f"t{i}"} for i in range(7)]
        real = self.answer

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            r._content = r.content.replace(b'"catalogid": "t1"', f'"catalogid": "{(params or json)["cid"]}"'.encode())
            return r
        self.request.side_effect = answer
        self.assertEqual(tasks.run_task(tasks.create_task(some)), 0)
        self.texts = dict(self.cut)
        task_id = tasks.create_task(some, True)
        self.assertEqual(tasks.run_task(task_id), 7)
        self.assertEqual(tasks.get_task(task_id)["status"], tasks.FINISHED)
        self.assertTrue(all(t["reason"].startswith("NotReplaced: ") for t in tasks.get_task(task_id)["tables"]))
        self.assertIsNone(lock.read_block())
        self.texts = {}
        self.assertRaises(client.Blocked, tasks.run_task, tasks.create_task(some, True))
        self.assertEqual(lock.read_block()["kind"], "FAILURES")

    def test_list_without_total(self):
        # 没写总数就不能证明清单没被截断：能用，但不算完整 / without the total nobody knows whether the list was cut off
        real = self.answer

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            if params:
                r._content = text_of({"list": INDICATORS}).encode()
            return r
        self.request.side_effect = answer
        report = completeness.check_version(NATIONAL, self.collect())
        self.assertEqual((report["status"], report["reasons"]), (UNKNOWN, ["the website did not say how many indicators there are"]))


class TestUnreadableDates(FakeTables):
    """
    The website writes a date that nobody can read: this table is not known to be complete, and nothing else stops
    网站写了读不懂的日期：只有这张表无法确认，别的都不停。
    """
    def setUp(self):
        super().setUp()
        self.texts = {p: "1" for p in all_periods("3", datetime.now().year)}
        self.date, real = {}, self.answer

        def answer(method, url, params=None, json=None, **more):
            r = real(method, url, params, json, **more)
            if params and params.get("cid") in self.date:
                r._content = text_of({"list": [{**INDICATORS[0], **self.date[params["cid"]]}, *INDICATORS[1:]], "total": len(INDICATORS)}).encode()
            elif json and json["cid"] != NATIONAL["id"]:
                r._content = text_of(values({**NATIONAL, "id": json["cid"]}, json["indicatorIds"], self.texts)).encode()
            return r
        self.request.side_effect = answer

    def test_complete_cells_are_not_enough(self):
        # 每一格都在也只能是无法确认，不管哪个日期 / unknown even if every cell is there
        for wrong in BAD_DATES:
            self.date = {NATIONAL["id"]: {"daterange_edate": wrong}}
            with self.subTest(wrong=wrong):
                folder = self.collect(refresh=True)
                report = completeness.check_version(NATIONAL, folder)
                self.assertEqual((report["status"], report["cells"].get(NOT_KNOWN)), (UNKNOWN, None))
                self.assertEqual(report["reasons"], [f"the end date of indicator 指标a (a) cannot be read: {json.dumps(wrong, ensure_ascii=False)}"])

    def test_old_file(self):
        save_old(NATIONAL, [{**INDICATORS[0], "daterange_sdate": "2020-13-01"}, *INDICATORS[1:]], [values(NATIONAL, "ab", self.texts)])
        report = completeness.in_use(completeness.check_saved(NATIONAL))
        self.assertEqual(report["status"], UNKNOWN)
        self.assertIn('the start date of indicator 指标a (a) cannot be read: "2020-13-01"', report["reasons"])

    def test_other_tables_go_on(self):
        # 一张表的日期坏了，任务照样做完，后面的表照常 / the task goes on to the end, the next table is complete
        other = {**NATIONAL, "id": "t9"}
        self.date = {NATIONAL["id"]: {"daterange_edate": "2020/01/01"}}
        task = tasks.create_task([NATIONAL, other])
        self.assertEqual(tasks.run_task(task), 0)
        self.assertEqual([t["status"] for t in tasks.get_task(task)["tables"]], [tasks.DONE] * 2)
        found = [completeness.in_use(completeness.check_saved(t))["status"] for t in (NATIONAL, other)]
        self.assertEqual(found, [UNKNOWN, COMPLETE])

    def test_refused_version_names_the_date(self):
        # 以前靠日期说明的格子说不清了：不换上，失败原因写明日期原文 / cells that the date explained are not known now: not used, the reason names the date
        self.texts = {p: "1" for p in self.texts if p >= "2020"}
        good = {"daterange_sdate": "2020-01-01 00:00:00"}
        both = [{**x, **good} for x in INDICATORS]
        self.lists(both)
        first = self.collect()
        self.assertEqual(completeness.check_version(NATIONAL, first)["status"], COMPLETE)
        for number, end in ((1, ""), (2, " and 1 more")):
            self.lists([{**x, "daterange_sdate": "2020/01/01"} if i < number else x for i, x in enumerate(both)])
            task = tasks.create_task([NATIONAL], True)
            tasks.run_task(task)
            reason = tasks.get_task(task)["tables"][0]["reason"]
            self.assertRegex(reason, r'cells are missing, the cause is not known: the start date of indicator 指标a \(a\) cannot be read: "2020/01/01"' + end + "$")
            self.assertEqual(storage.load_good(NATIONAL)[0]["version"], first.name)

    def lists(self, indicators):
        """之后网站返回这份指标清单 / from now on the website sends this list"""
        def answer(method, url, params=None, json=None, **more):
            r = self.answer(method, url, params, json, **more)
            if params:
                r._content = text_of({"list": indicators, "total": len(indicators)}).encode()
            return r
        self.request.side_effect = answer


class TestVersionsAreChecked(FakeTables):
    def setUp(self):
        super().setUp()
        self.texts = {p: "" for p in all_periods("3", datetime.now().year)} | {"2025YY": "1.50"}

    def report(self, table=NATIONAL):
        return completeness.in_use(completeness.check_saved(table))

    def test_complete_table(self):
        self.collect()
        report = self.report()
        self.assertEqual((report["status"], report["reasons"]), (COMPLETE, []))
        self.assertEqual([b["state"] for b in report["batches"]], ["good", "good"])
        # 索引里也有结论 / the index has the status too
        with contextlib.closing(index.open_index()) as conn:
            self.assertEqual(conn.execute("SELECT status, reasons FROM versions").fetchall(), [(COMPLETE, "")])

    def test_unknown_is_not_complete(self):
        # 响应都好，但少了 2000 年：保存下来，不算完整 / all responses are good, but the year 2000 is lost
        del self.texts["2000YY"]
        self.texts["1949YY"] = "1"
        self.collect()
        report = self.report()
        self.assertEqual((report["status"], report["cells"][NOT_KNOWN]), (UNKNOWN, 2))
        self.assertIsNone(storage.file_problem(NATIONAL))

    def test_every_bad_response_is_named(self):
        folder = self.collect(PROVINCE)
        files = {p.name: p.read_bytes() for p in folder.iterdir()}
        first, second = (storage.read_file(folder / f"00{n}.json.gz") for n in (1, 2))
        asked = first["request"]["json"]

        def write(doc):
            (folder / "001.json.gz").unlink()
            storage.write_file(folder / "001.json.gz", doc)

        def ask(**changes):
            write({**first, "request": {"json": {**asked, **changes}}})

        cases = {
            "missing": [lambda: (folder / "001.json.gz").unlink()],
            "damaged": [lambda: (folder / "001.json.gz").write_bytes(b""),
                        lambda: (folder / "001.json.gz").write_bytes(files["001.json.gz"][:-20]),
                        lambda: write({**first, "response": first["response"][:-30]}),
                        lambda: write({**first, "response": '{"success": false, "data": [1]}'})],
            "empty": [lambda: write({**first, "response": text_of([])})],
            "wrong": [lambda: write({**second, "number": 1}),       # 重复的响应 / the same response twice
                      lambda: write({**first, "response": second["response"]}),
                      lambda: ask(das=PROVINCES[:5]), lambda: ask(dts=["2020YY-2026YY"]), lambda: ask(cid="t9"), lambda: ask(rootId="x"),
                      lambda: write({**first, "status": 500})],
        }
        for finished in (True, False):
            for state, changes in cases.items():
                for n, change in enumerate(changes):
                    with self.subTest(f"{state} {n}", finished=finished):
                        change()
                        if not finished:
                            (folder / storage.LAST_FILE).unlink()
                        report = completeness.check_version(PROVINCE, folder)
                        self.assertEqual(report["status"], INCOMPLETE)
                        # 只有 1 号有问题，2 号照常检查 / only number 1 is bad, number 2 is still checked
                        states = [b["state"] for b in report["batches"]]
                        # 抓完的版本有校验码，任何改动都先算损坏 / a finished version has digests, any change is damage
                        wanted = state if not finished or state == "missing" else "damaged"
                        self.assertEqual(states, ["good", wanted, "good"])
                        self.assertTrue(any("response 001" in r for r in report["reasons"]))
                        self.assertGreater(report["cells"][NOT_FETCHED], 0)
                        for path in folder.iterdir():
                            path.unlink()
                        for name, content in files.items():
                            (folder / name).write_bytes(content)

    def test_changed_files_with_new_digests(self):
        # 改了文件，连校验码也一起改：内容对不上仍然能发现 / files are changed together with the digests
        folder = self.collect(PROVINCE)
        files = {p.name: p.read_bytes() for p in folder.iterdir()}
        first = storage.read_file(folder / "000.json.gz")
        values = storage.read_file(folder / "001.json.gz")
        last = storage.read_file(folder / storage.LAST_FILE)

        def write(name, doc):
            (folder / name).unlink()
            storage.write_file(folder / name, doc)
            if name != storage.LAST_FILE:
                new = [{**x, "sha256": storage.file_digest(folder / x["name"])} for x in last["files"]]
                write(storage.LAST_FILE, {**last, "files": new})

        def params(**more):
            return {**first, "request": {"params": {**first["request"]["params"], **more}}}

        cases = [("001.json.gz", {**values, "number": 99}), ("001.json.gz", {**values, "kind": "indicators"}),
                 ("001.json.gz", {**values, "request": {**values["request"], "params": {"limit": "10"}}}),
                 ("001.json.gz", {**values, "fetched_at": "2001-01-01T00:00:00"}),
                 ("000.json.gz", params(dt="2025YY")), ("000.json.gz", params(name="x")), ("000.json.gz", params(extra="1")),
                 ("000.json.gz", {**first, "request": {**first["request"], "json": {}}})]
        cases += [(storage.LAST_FILE, {**last, **x}) for x in (
            {"format": 999}, {"database": "x"}, {"started_at": "1999-01-01T00:00:00"}, {"fetched_at": "1999-01-01T00:00:00"},
            {"files": last["files"] + last["files"][1:2]}, {"files": last["files"][:-1]}, {"files": []},
            {"files": [{**x, "sha256": ""} for x in last["files"]]}, {"files": [{**x, "sha256": None} for x in last["files"]]},
            {"files": [{"name": x["name"]} for x in last["files"]]}, {"table": {**last["table"], "id": "t9"}})]
        for name, doc in cases:
            with self.subTest(name, doc=str(doc)[:90]):
                write(name, doc)
                self.assertEqual(completeness.check_version(PROVINCE, folder)["status"], INCOMPLETE)
                self.assertRaises(Exception, storage.load_version, folder)
                # 索引的两个结论不矛盾 / the two answers in the index agree
                with contextlib.redirect_stdout(io.StringIO()):
                    index.rebuild()
                with contextlib.closing(index.open_index()) as conn:
                    self.assertEqual(conn.execute("SELECT problem IS NULL, status FROM versions").fetchall(), [(0, INCOMPLETE)])
                for path in folder.iterdir():
                    path.unlink()
                for file, content in files.items():
                    (folder / file).write_bytes(content)
        self.assertNotEqual(completeness.check_version(PROVINCE, folder)["status"], INCOMPLETE)

    def test_root_id_is_not_the_same_as_in_the_catalog(self):
        folder = self.collect()
        self.assertEqual(completeness.check_version(NATIONAL, folder)["status"], COMPLETE)
        report = completeness.check_version({**NATIONAL, "root_id": "other"}, folder)
        self.assertEqual((report["status"], report["reasons"]), (UNKNOWN, ["root_id is not the same as in the catalog"]))

    def test_old_version_in_a_later_year(self):
        # 今年抓的版本，明年检查结论不变 / a version from this year is still complete next year
        folder = self.collect()
        with patch("fetcher.datetime") as fake:
            fake.now.return_value = datetime(datetime.now().year + 1, 5, 1)
            self.assertEqual(completeness.check_version(NATIONAL, folder)["status"], COMPLETE)
            self.assertIsNone(storage.file_problem(NATIONAL))

    def test_other_problems(self):
        folder = self.collect(PROVINCE)
        good = (folder / "000.json.gz").read_bytes()
        (folder / "003.json.gz").write_bytes((folder / "002.json.gz").read_bytes())
        (folder / ".DS_Store").write_bytes(b"x")
        self.assertFalse([r for r in self.report(PROVINCE)["reasons"] if "003" in r])       # 没有列出的文件不影响 / files that are not in the list do not matter
        self.assertIsNone(storage.load_checked(PROVINCE)[1])
        last = (folder / storage.LAST_FILE).read_bytes()
        (folder / storage.LAST_FILE).unlink()
        self.assertIn("files that are not needed: 003.json.gz", self.report(PROVINCE)["reasons"])
        (folder / storage.LAST_FILE).write_bytes(last)
        (folder / "003.json.gz").unlink()
        # 指标清单坏了：不知道应该有哪些响应 / without the indicators nobody knows what is needed
        (folder / "000.json.gz").write_bytes(b"x")
        report = self.report(PROVINCE)
        self.assertEqual((report["status"], len(report["batches"])), (INCOMPLETE, 1))
        (folder / "000.json.gz").write_bytes(good)
        (folder / storage.LAST_FILE).write_bytes(b"x")
        self.assertEqual(self.report(PROVINCE)["status"], INCOMPLETE)

    def quarters(self, first="198601SS", without=()):
        """从 first 开始每个季度一格，只有 2013 年起有数值 / one cell for every quarter, values only since 2013"""
        return {p: "1" if p >= "201301SS" else "" for p in all_periods("2", 2026) if p >= first and p not in without}

    def quarter_report(self, texts, change=None):
        """抓一张季度表并检查。change(指标编号, 期间) 为真时去掉这一格 / change says which cells are left out"""
        table = {**NATIONAL, "code": "2"}
        self.texts = texts
        answer = self.request.side_effect

        def changed(method, url, params=None, json=None, **more):
            r = answer(method, url, params=params, json=json, **more)
            if json and change:
                doc = values(table, json["indicatorIds"], texts)
                for p in doc:
                    p["values"] = [v for v in p["values"] if not change(v["_id"], p["code"])]
                r._content = text_of([p for p in doc if p["values"]]).encode()
            return r
        self.request.side_effect = changed
        forget(table)
        self.collect(table)
        self.request.side_effect = answer
        return self.report(table)

    def test_periods_that_the_website_does_not_have(self):
        # 季度从 1986 年一季度开始：更早的 148 个季度是“没有提供”，单独计数；之后的空值仍是空值
        # quarters start in 1986: the 148 quarters before are counted apart, empty cells after that stay empty cells
        report = self.quarter_report(self.quarters())
        self.assertEqual((report["status"], report["cells"][NOT_OFFERED], report["unknown"]), (COMPLETE, 148 * 2, []))
        self.assertEqual(report["cells"][BLANK], (2013 - 1986) * 4 * 2)
        self.assertNotIn(NOT_KNOWN, report["cells"])
        self.assertEqual(report["reasons"], ["296 cells before 198601SS are not offered by the website, the first period with a value is 201301SS"])

    def test_other_lost_periods_stay_unknown(self):
        cases = {
            # 中间缺一期：只有这一期无法确认 / one quarter in the middle is lost
            "gap": (self.quarters(without=["200001SS"]), None, 2, 296),
            # 响应从 2000 年才开始，像是被截断 / starts in 2000, perhaps the response was cut off
            "cut off": (self.quarters("200001SS"), None, (2000 - 1949) * 4 * 2, 0),
            # 一个指标晚一期开始 / one indicator starts later than the other
            "not the same start": (self.quarters(), lambda i, p: i == "b" and p == "198601SS", 296 + 1, 0),
            # 网站给了更早的一期，说明它有更早的 / the website has something earlier
            "earlier period": ({**self.quarters(), "198001SS": ""}, lambda i, p: i == "b" and p == "198001SS", 296 - 1, 0),
        }
        for name, (texts, change, unknown, early) in cases.items():
            with self.subTest(name):
                report = self.quarter_report(texts, change)
                self.assertEqual((report["status"], report["cells"][NOT_KNOWN], report["cells"].get(NOT_OFFERED, 0)), (UNKNOWN, unknown, early))
                self.assertEqual(sum(x[2] for x in report["unknown"]), unknown)

    def test_early_periods_need_good_responses(self):
        # 有一个响应坏了，就不能说网站没有提供 / with one bad response nothing is said about early periods
        self.quarter_report(self.quarters())
        table = {**NATIONAL, "code": "2"}
        storage.batch_file(storage.list_versions(table)[0], 1).write_bytes(b"x")
        report = self.report(table)
        self.assertEqual((report["status"], NOT_OFFERED in report["cells"]), (INCOMPLETE, False))

    def test_index_follows_new_rules(self):
        self.collect()
        with patch.object(index, "rebuild") as rebuild, contextlib.closing(index.open_index()):
            rebuild.assert_not_called()
        with patch.object(index, "RULES", index.RULES + 1), patch.object(index, "rebuild") as rebuild, contextlib.closing(index.open_index()):
            rebuild.assert_called_once()

    def test_newest_finished_version_is_used(self):
        first = self.collect()
        with patch.object(storage, "load_checked", return_value=(None, "not saved")), patch("tasks.load_checked", return_value=(None, "x")), \
                self.assertRaises(Exception):
            tasks.get_doc(NATIONAL)
        second = storage.list_versions(NATIONAL)[0]
        self.assertNotEqual(first, second)
        (second / storage.LAST_FILE).unlink()       # 丢了文件的还是正在用的，不退回更早的 / it lost a file, but it is still the one in use
        reports = completeness.check_saved(NATIONAL)
        self.assertEqual([r["status"] for r in reports], [INCOMPLETE, COMPLETE])
        self.assertEqual(completeness.in_use(reports)["version"], second.name)

    def test_old_file_is_never_complete(self):
        save_old(NATIONAL, INDICATORS, [values(NATIONAL, "ab", self.texts)])
        self.assertEqual(self.report()["status"], UNKNOWN)
        storage.table_file(NATIONAL).write_bytes(b"x")
        self.assertEqual(self.report()["status"], INCOMPLETE)

    def test_command(self):
        def run(*args, tables=(NATIONAL, PROVINCE)):
            with patch.object(completeness, "saved_tables", return_value=list(tables)), \
                    patch("sys.argv", ["completeness.py", *args]), contextlib.redirect_stdout(io.StringIO()) as out:
                return completeness.main(), out.getvalue()
        self.assertEqual(run("3:no")[0], 2)
        self.assertEqual(run("3:t1", tables=[NATIONAL])[0], 1)
        folder = self.collect()
        code, text = run(tables=[NATIONAL])
        self.assertEqual(code, 0)
        self.assertIn("1 complete", text)
        (folder / "001.json.gz").unlink()
        code, text = run("3:t1", tables=[NATIONAL])
        self.assertEqual(code, 1)
        self.assertIn("response 001: missing", text)


@unittest.skipUnless(READY, "the sample files are not in data/")
class TestRealSamples(unittest.TestCase):
    def test_old_samples(self):
        # 旧样本都不算完整。两张季度表没写开始时间，1986 年以前没有返回，说不清
        # no old sample is complete. Two quarterly tables have no start date and nothing before 1986
        for table in TABLES:
            with self.subTest(table["path"]):
                report = completeness.check_old_file(table)
                self.assertEqual(report["status"], UNKNOWN)
                periods = {x[1] for x in report["unknown"]}
                # 旧的年度文件里没有 1948 年；分省那张写明了从 2000 年开始 / the old yearly files do not have 1948, the one with provinces says that it begins in 2000
                self.assertEqual(periods, {p for p in all_periods(table["code"], 1985)} if table["code"] in "25" else {"1948YY"} if table["code"] == "3" else set())


if __name__ == "__main__":
    unittest.main()

"""
Test the catalog tree with a fake website. No request is sent.
Run: python -m unittest
"""
import contextlib
import copy
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

import catalog
import client
import config
import lock
import storage
from catalog import compare, crawl_tree, load_tables, old_nodes, read_nodes, tables_in, tree_summary
from client import RequestFailed
from config import CATEGORIES, DATABASES
from test_fetcher import FakeWebsite, ok, reply

OLD_FILES = {code: Path(__file__).parent / "data" / f"catalog_{code}.json" for code in DATABASES}


def folder(key, name=None):
    return {"_id": key, "name": name or f"name {key}", "isLeaf": False, "sort": 7}


def leaf(key, name=None, **more):
    return {**folder(key, name), "isLeaf": True, **more}


# 一个小网站：文件夹编号 -> 里面的内容。名称故意带空格，字段比程序用到的多
SITE = {
    "": [folder("root", "年度数据 ")],
    "root": [folder("f2", " 价格指数"), folder("f9", "工业"), folder("f1", "人口"), leaf("t0", "单独的表")],
    "f2": [leaf("t3", "表三 "), folder("f3", "分类"), leaf("t1", "表一", explain="说明\n第二行")],
    "f3": [leaf("t2", "表二")],
    "f1": [],
    "f9": [leaf("t9", "不该打开")],
}


# 除了 true，其他写法都不算成功
NOT_TRUE = [False, None, 0, 1, 1.0, 0.0, "", "true", "false", "0", [], [1], {}]


def items_in(tree):
    """文件夹编号 -> 保存的原文里的内容"""
    return {f["id"]: json.loads(f["response"])["data"] for f in tree["folders"]}


class FakeCatalog(FakeWebsite):
    def setUp(self):
        super().setUp()
        self.site = copy.deepcopy(SITE)
        self.asked = []
        self.request.side_effect = self.answer

    def answer(self, method, url, params, **_):
        self.asked.append(params["pid"])
        return ok(copy.deepcopy(self.site.get(params["pid"], [])))

    def nodes(self, categories=CATEGORIES):
        return read_nodes(crawl_tree("3", categories=categories))

    def run_main(self, *args):
        out = io.StringIO()
        with patch.object(sys, "argv", ["catalog.py", *args]), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out):
            try:
                code = catalog.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()


class TestTree(FakeCatalog):
    def test_everything_is_kept_as_it_is(self):
        # 显式传入旧 10 类列表验证历史白名单兼容 / Explicit legacy list verifies historical snapshot compatibility
        tree = crawl_tree("3", categories=CATEGORIES)
        # 每个打开的文件夹都和网站的响应完全一样，包括顺序、空格和用不到的字段
        self.assertEqual(items_in(tree), {k: x for k, x in SITE.items() if k != "f9"})
        # 每个文件夹只请求一次，没选的类别不打开，但还在目录树里
        self.assertEqual(self.asked, ["", "root", "f2", "f1", "f3"])
        nodes = read_nodes(tree)
        self.assertEqual(list(nodes), ["root", "f2", "t3", "f3", "t2", "t1", "f9", "f1", "t0"])
        self.assertEqual((nodes["f9"]["type"], nodes["f9"]["opened"]), ("folder", False))
        self.assertEqual((nodes["t2"]["parents"], nodes["t2"]["paths"]), (["f3"], ["年度数据 / 价格指数 / 分类 / 表二"]))

    def test_saved_tree_is_the_same(self):
        tree = crawl_tree("3")
        storage.save_tree(tree)
        self.assertEqual(storage.read_file(storage.list_trees("3")[0]), tree)
        tables = load_tables("3")
        self.assertEqual([t["id"] for t in tables], ["t3", "t2", "t1", "t9", "t0"])
        self.assertEqual(tables[2], {"id": "t1", "path": "年度数据 / 价格指数 / 表一", "explain": "说明\n第二行",
                                     "code": "3", "root_id": "root"})

    def test_original_text_is_saved(self):
        # 小数、空格、换行、多余字段和响应外层，和网站返回的一个字都不差
        texts = {
            "": '{"success":true,"code": 200.50, "data":[{"_id":"root","name":"年度数据","isLeaf":false}]}',
            "root": '{ "data" : [ {"_id":"f1", "name":"人口", "isLeaf":0, "sort":1.250, "big":1e3} ],\n "success":true }\n',
            "f1": '{"success":true,"data":[{"_id":"t1","name":"\\u8868","isLeaf":1,"x":0.10,"explain":"甲"}]}',
        }

        def answer(method, url, params, **_):
            r = requests.Response()
            r.status_code, r._content = 200, texts[params["pid"]].encode()
            return r

        self.request.side_effect = answer
        storage.save_tree(crawl_tree("3"))
        saved = storage.read_file(storage.list_trees("3")[0])
        self.assertEqual({f["id"]: f["response"] for f in saved["folders"]}, texts)
        self.assertEqual([(t["id"], t["path"], t["explain"]) for t in load_tables("3")], [("t1", "年度数据 / 人口 / 表", "甲")])

    def test_text_that_is_not_utf8(self):
        # 不是 UTF-8 就全部停下，不保存变样的文字 / not UTF-8: everything stops, a changed text is never saved
        r = requests.Response()
        r.status_code, r._content = 200, json.dumps({"success": True, "data": [folder("root")]}).encode("utf-16")
        self.request.side_effect = None
        self.request.return_value = r
        self.assertEqual(self.run_main("--update", "3")[0], 1)
        with self.assertRaisesRegex(client.Blocked, "not UTF-8"):
            client.ask("GET", "x")
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(storage.list_trees("3"), [])

    def test_same_time_does_not_overwrite(self):
        first = crawl_tree("3")
        self.site["f1"] = [leaf("t5")]
        second = {**crawl_tree("3"), "fetched_at": first["fetched_at"]}
        storage.save_tree(first)
        storage.save_tree(second)
        storage.save_tree(first)
        self.assertEqual([storage.read_file(p) for p in storage.list_trees("3")], [first, second, first])

    def test_table_in_two_folders_counts_once(self):
        self.site["f1"] = [leaf("t1", "表一")]
        tree = crawl_tree("3")
        self.assertEqual([t["id"] for t in tables_in(tree)], ["t3", "t2", "t1", "t9", "t0"])
        self.assertEqual(read_nodes(tree)["t1"]["parents"], ["f2", "f1"])

    def test_bad_catalog_is_refused(self):
        cases = {
            "not a list": ("f2", {}), "not a dict": ("f2", ["x"]),
            "no id": ("f2", [{"name": "x", "isLeaf": True}]), "blank id": ("f2", [leaf(" ")]),
            "blank name": ("f2", [leaf("a", " ")]), "no name": ("f2", [{"_id": "a", "isLeaf": True}]),
            "no isLeaf": ("f2", [{"_id": "a", "name": "x"}]), "text isLeaf": ("f2", [{**leaf("a"), "isLeaf": "0"}]),
            **{f"isLeaf {x!r}": ("f2", [{**leaf("a"), "isLeaf": x}]) for x in (None, 2, -1, 1.0, 0.0, "1", "true", [], {})},
            "same id twice": ("f2", [leaf("a"), leaf("a")]),
            "circle": ("f3", [folder("f2")]), "itself": ("f3", [folder("f3")]),
            "table and folder": ("f1", [folder("t1")]), "folder in two places": ("f1", [folder("f3")]),
            "no top": ("", []), "two tops": ("", [folder("a"), folder("b")]), "top is a table": ("", [leaf("a")]),
        }
        for name, (key, items) in cases.items():
            with self.subTest(name):
                self.site = {**copy.deepcopy(SITE), key: items}
                with self.assertRaises(RequestFailed):
                    crawl_tree("3")
                self.assertEqual(self.run_main("--update", "3")[0], 1)
                self.assertEqual(storage.list_trees("3"), [])       # 有一处不对，整个库都不保存

    def test_bad_file_is_not_used(self):
        # 最新的目录坏了：提示并改用前一份，坏文件不删除
        storage.save_tree(crawl_tree("3"))
        good = storage.read_file(storage.list_trees("3")[0])
        def without(key):
            return {**good, "folders": [f for f in good["folders"] if f["id"] != key]}

        def answer(key, text):
            return {**good, "folders": [{**f, "response": text} if f["id"] == key else f for f in good["folders"]]}

        # 少了任何一个该打开的文件夹，或者原文坏了，都不能用
        cases = [without(f["id"]) for f in good["folders"]]
        cases += [{**good, "folders": good["folders"][:2]}, {**good, "folders": []}, {**good, "categories": []}]
        cases += [answer("", '{"success": true, "data": []}'), answer("root", '{"success": true, "data": []}'), answer("f2", "{"), answer("f2", "{}")]
        # 网站说失败的响应，内容是空的也不能当成“没有表”
        cases += [answer(key, json.dumps({**more, "data": items})) for more in [{}] + [{"success": x} for x in NOT_TRUE]
                  for key, items in (("f1", []), ("f2", []), ("f2", SITE["f2"]))]
        cases += [answer("f1", '{"success": true, "data": null}'), answer("f1", "[]"), answer("f1", "null")]
        # 每个文件夹的读取时间也要有
        for n, one in enumerate(good["folders"]):
            for bad in ({k: x for k, x in one.items() if k != "fetched_at"}, {**one, "fetched_at": "2026-01-01"},
                        {**one, "fetched_at": "2026-01-01T00:00:00Z"}, {**one, "fetched_at": "2026-01-01T00:00:00+08:00"},
                        {**one, "fetched_at": None}, {**one, "fetched_at": "T"}):
                cases.append({**good, "folders": good["folders"][:n] + [bad] + good["folders"][n + 1:]})
        cases += [{**good, "fetched_at": bad} for bad in ("2026-01-01", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00+08:00")]
        cases += [{}, {**good, "code": "2"}, {**good, "folders": good["folders"][:-1] + good["folders"][-1:] * 2},
                 {**good, "fetched_at": "x"}]
        for number, bad in enumerate(cases):
            with self.subTest(number):
                path = storage.DATA / "catalog" / f"3_9999_{number}.json.gz"
                storage.write_file(path, bad)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(load_tables("3"), tables_in(good))
                self.assertIn("Bad catalog file", out.getvalue())
                self.assertTrue(path.exists())
                path.unlink()


class TestCommand(FakeCatalog):
    def test_only_update_goes_online(self):
        for args, wanted in {(): 0, ("--help",): 0, ("--update", "9"): 2, ("3",): 2, ("--up",): 2}.items():
            with self.subTest(args):
                self.assertEqual(self.run_main(*args)[0], wanted)
                self.assertEqual(self.asked, [])
                self.assertEqual(list(storage.DATA.iterdir()), [])

    def test_update_keeps_old_files(self):
        code, text = self.run_main("--update", "3", "3")
        self.assertEqual((code, len(storage.list_trees("3")), len(self.asked)), (0, 1, 6))
        self.assertIn("5 unique tables (5 mounts), 5 opened folders, mode=all", text)
        self.assertIn("0 folders not opened: none", text)
        self.assertIn("1 empty folders: 年度数据 / 人口", text)
        first = storage.list_trees("3")[0].read_bytes()
        self.site["f1"] = [leaf("t5", "新表")]
        code, text = self.run_main("--update", "3")
        self.assertIn("1 changes since", text)
        self.assertIn("added table t5", text)
        self.assertEqual(len(storage.list_trees("3")), 2)
        self.assertEqual(storage.list_trees("3")[1].read_bytes(), first)
        self.assertIn("added table t5", self.run_main()[1])       # 离线也能再看一次

    def test_one_bad_database_does_not_stop_others(self):
        # 年度库里同一个编号又是表又是文件夹：只有它失败，季度库照常
        good = copy.deepcopy(SITE)
        bad = {**copy.deepcopy(SITE), "f1": [folder("t1")], "t1": []}
        self.request.side_effect = lambda method, url, params, **_: ok(
            copy.deepcopy((bad if params["code"] == "3" else good)[params["pid"]]))
        code, text = self.run_main("--update", "3", "2")
        self.assertEqual((code, len(storage.list_trees("3")), len(storage.list_trees("2"))), (1, 0, 1))
        self.assertIn("both a table and a folder: t1", text)

    def test_only_true_is_a_success(self):
        for value in NOT_TRUE:
            with self.subTest(value):
                self.request.side_effect = None
                self.request.reset_mock()
                self.request.return_value = reply({"success": value, "data": [folder("root")]})
                self.assertEqual(self.run_main("--update", "3")[0], 1)
                self.assertEqual(self.request.call_count, 4)
                self.assertEqual(storage.list_trees("3"), [])

    def test_isleaf_as_numbers(self):
        # 1/0 和 true/false 意思一样，得到的表也一样
        wanted = tables_in(crawl_tree("3"))
        for items in self.site.values():
            for item in items:
                item["isLeaf"] = int(item["isLeaf"])
        self.assertEqual(tables_in(crawl_tree("3")), wanted)

    def test_all_databases_and_failures(self):
        self.assertEqual(self.run_main("--update")[0], 0)
        self.assertEqual({p.name[0] for p in (storage.DATA / "catalog").iterdir()}, set(DATABASES))
        # 受限立即停，已保存的不变
        self.request.side_effect = None
        self.request.reset_mock()
        for status in (401, 403, 429):
            self.request.reset_mock()
            self.request.return_value = reply({}, status)
            code, text = self.run_main("--update")
            self.assertEqual((code, self.request.call_count), (1, 1))
            self.assertIn("Stopped", text)
            # 再运行一次也不请求，直到用户明确说继续 / the next run asks nothing until the user says go on
            code, text = self.run_main("--update")
            self.assertEqual((code, self.request.call_count), (1, 1))
            self.assertIn("python tasks.py resume", text)
            lock.clear_block(lock.read_block())
        self.assertEqual(len(list((storage.DATA / "catalog").iterdir())), 6)


class TestCompare(FakeCatalog):
    def changes(self, change):
        """改动网站以后，和原来的目录相比有什么不同"""
        self.site = copy.deepcopy(SITE)
        before = self.nodes()
        change(self.site)
        after = self.nodes()
        back = {(what, key) for what, _, key, _ in compare(after, before)}
        return {(what, key) for what, _, key, _ in compare(before, after)}, back

    def test_each_change(self):
        def move(site):
            site["f1"].append(site["f2"].pop(0))

        def swap(site):
            site["f2"].reverse()

        def rename(site):
            site["f2"][1]["name"] = "新分类"

        def note(site):
            site["f2"][2]["explain"] = None

        def close(site):
            site["root"][0]["name"] = "没有选的类别"

        cases = {
            "nothing": (lambda site: None, set(), set()),
            "new table": (lambda site: site["f3"].insert(0, leaf("t7")), {("added", "t7")}, {("removed", "t7")}),
            "new folder": (lambda site: (site["f1"].append(folder("f7")), site.update(f7=[leaf("t7")])),
                           {("added", "f7"), ("added", "t7")}, {("removed", "f7"), ("removed", "t7")}),
            "moved": (move, *[{("parents changed", "t3"), ("paths changed", "t3")}] * 2),
            "order": (swap, *[{("order changed", "f2")}] * 2),
            "renamed": (rename, *[{("name changed", "f3"), ("paths changed", "f3"), ("paths changed", "t2")}] * 2),
            "explain": (note, *[{("explain changed", "t1")}] * 2),
            "extra space": (lambda site: site["f3"][0].update(name="表二 "), *[{("name changed", "t2")}] * 2),
        }
        for name, (change, wanted, back) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.changes(change), (wanted, back))
        # 文件夹这次没打开：里面的不能说成下线，反过来也不能说成新增
        found, back = self.changes(close)
        self.assertEqual({key for what, key in found if what == "not read this time"}, {"t3", "f3", "t2", "t1"})
        self.assertEqual({key for what, key in back if what == "read for the first time"}, {"t3", "f3", "t2", "t1"})
        self.assertFalse({what for what, _ in found | back} & {"added", "removed"})

    def test_table_in_two_places(self):
        # t 同时在两个类别里。有一个类别没打开时，不能断定它新增或下线
        def tree(a_name, a, b):
            self.site = {"": [folder("root")], "root": [folder("a", a_name), folder("b", "人口")],
                         "a": a, "b": b}
            return self.nodes()

        t, both = leaf("t"), tree("价格指数", [leaf("t")], [leaf("t")])
        cases = {
            "only seen in the closed one": (tree("没有选的类别", [t], []), "not read this time", "read for the first time"),
            "gone from both": (tree("价格指数", [], []), "removed", "added"),
            "gone from one": (tree("价格指数", [t], []), "parents changed", "parents changed"),
            "one is closed": (tree("没有选的类别", [t], [t]), None, None),
        }
        for name, (other, there, back) in cases.items():
            with self.subTest(name):
                for old, new, wanted in ((both, other, there), (other, both, back)):
                    found = {what for what, _, key, _ in compare(old, new) if key == "t"}
                    self.assertEqual(found - {"paths changed"}, {wanted} - {None})
                    self.assertEqual("paths changed" in found, wanted == "parents changed")

    def test_folder_becomes_a_table(self):
        found, _ = self.changes(lambda site: site.update(f2=[leaf("t3", "表三 "), leaf("f3", "分类"), site["f2"][2]]))
        self.assertEqual(found, {("type changed", "f3"), ("removed", "t2")})

    def test_old_catalog_file_without_a_category(self):
        # 旧目录里只有人口：价格指数以前没看过，不能说是新增。人口里多出来的才是
        self.site["f1"] = [leaf("p1"), leaf("p2")]
        nodes = self.nodes()
        old = [{"id": "p1", "path": "年度数据 / 人口 / name p1", "explain": None}]
        self.assertEqual({(what, key) for what, _, key, _ in compare(old_nodes(old), nodes)},
                         {("added", "p2")} | {("read for the first time", k) for k in ("t0", "t1", "t2", "t3")})
        self.assertEqual({what for what, *_ in compare(old_nodes([]), nodes)}, {"read for the first time"})

    def test_old_catalog_file(self):
        # 旧目录只有表和路径，只比较表（用旧白名单快照模拟未读类别） / Compare legacy snapshot with unopened folder
        nodes, tables = self.nodes(categories=CATEGORIES), tables_in(crawl_tree("3", categories=CATEGORIES))
        self.assertEqual(compare(old_nodes(tables), nodes), [])
        tables[0]["path"] = "年度数据 / 价格指数 / 旧名"
        tables[1]["id"] = "gone"
        tables[2]["explain"] = "旧说明"
        tables.append({"id": "t9", "path": "年度数据 / 工业 / 不该打开", "explain": None})
        self.assertEqual({(what, key) for what, _, key, _ in compare(old_nodes(tables), nodes)},
                         {("paths changed", "t3"), ("removed", "gone"), ("added", "t2"), ("explain changed", "t1"),
                          ("not read this time", "t9")})


class TestN07AutoDiscovery(FakeCatalog):
    def test_auto_discovers_all_and_new_renamed_categories(self):
        # 取消白名单后：工业、新增分类、改名分类及 4 层深子目录全部自动发现并递归 / Auto-discover all levels
        self.site = {
            "": [folder("root", "年度数据")],
            "root": [folder("f_ind", "工业"), folder("f_new", "数字经济新类别"), folder("f_ren", "人口（新名）")],
            "f_ind": [folder("f_ind_sub", "工业产品产量")],
            "f_ind_sub": [folder("f_ind_leaf_dir", "烟草制品")],
            "f_ind_leaf_dir": [leaf("t_cig", "卷烟产量")],
            "f_new": [leaf("t_new", "算力规模")],
            "f_ren": [leaf("t_pop", "总人口")],
        }
        with patch("fetcher.fetch_table", side_effect=AssertionError("must not fetch table data")):
            code, out = self.run_main("--update", "3")
        self.assertEqual(code, 0, out)
        tree = next(catalog.good_trees("3"))
        self.assertIsNone(tree["categories"])
        self.assertEqual(tree["mode"], "all")
        tables = {t["id"]: t["path"] for t in tables_in(tree)}
        self.assertEqual(tables, {
            "t_cig": "年度数据 / 工业 / 工业产品产量 / 烟草制品 / 卷烟产量",
            "t_new": "年度数据 / 数字经济新类别 / 算力规模",
            "t_pop": "年度数据 / 人口（新名） / 总人口",
        })

    def test_batch_limit_150_and_resume_matches_full_crawl(self):
        # 180 个节点 + 单批上限 150 -> 分两批断点续采，结果与一次全抓一致 / 180 nodes with 150 cap and resume
        self.site = {"": [folder("root", "年度数据")], "root": []}
        for i in range(178):
            fid = f"d{i:03d}"
            self.site["root"].append(folder(fid, f"分类{i:03d}"))
            self.site[fid] = [leaf(f"t{i:03d}", f"表{i:03d}")]
        self.assertEqual(len(self.site), 180)
        # 批 1：严格停在 150 次 / Batch 1 stops strictly at 150 requests
        code1, out1 = self.run_main("--update", "3", "--max-requests", "150")
        self.assertEqual(code1, 1)
        self.assertEqual(len(self.asked), 150)
        self.assertEqual(storage.list_trees("3"), [])
        self.assertIsNotNone(storage.load_catalog_draft("3"))
        self.assertIn("150/150", out1)
        # 批 2：续采剩下 30 次并发布完整树 / Batch 2 resumes remaining 30 and publishes
        code2, out2 = self.run_main("--update", "3", "--max-requests", "150", "--resume")
        self.assertEqual(code2, 0, out2)
        self.assertEqual(len(self.asked), 180)
        self.assertIsNone(storage.load_catalog_draft("3"))
        resumed_tree = next(catalog.good_trees("3"))
        full_tree = crawl_tree("3")
        self.assertEqual(tables_in(resumed_tree), tables_in(full_tree))
        self.assertEqual(len(tables_in(resumed_tree)), 178)

    def test_retries_count_toward_max_requests(self):
        # 临时错误重试次数必须计入 --max-requests 总上限 / Retries must count toward --max-requests cap
        self.site = {
            "": [folder("root", "年度数据")],
            "root": [folder("f1", "工业"), folder("f2", "能源"), folder("f3", "金融")],
            "f1": [leaf("t1", "表一")], "f2": [leaf("t2", "表二")], "f3": [leaf("t3", "表三")],
        }
        calls = {"n": 0}

        def flaky(method, url, params, **_):
            calls["n"] += 1
            self.asked.append(params["pid"])
            # 第 3、4、5 次返回临时 503 触发重试 / Force retries on requests 3-5
            if calls["n"] in (3, 4, 5):
                return reply({}, 503)
            return ok(copy.deepcopy(self.site.get(params["pid"], [])))

        self.request.side_effect = flaky
        code, out = self.run_main("--update", "3", "--max-requests", "5")
        self.assertEqual(code, 1)
        # 含重试总请求数绝不超过 5 / Total HTTP requests including retries never exceed 5
        self.assertEqual(calls["n"], 5)
        self.assertEqual(storage.list_trees("3"), [])
        self.assertIsNotNone(storage.load_catalog_draft("3"))
        self.assertIn("5/5", out)
        # 恢复正常后 --resume 补全且清除草稿 / Resume finishes once healthy
        self.request.side_effect = self.answer
        code2, out2 = self.run_main("--update", "3", "--max-requests", "45", "--resume")
        self.assertEqual(code2, 0, out2)
        self.assertIsNone(storage.load_catalog_draft("3"))
        self.assertEqual(len(tables_in(next(catalog.good_trees("3")))), 3)

    def test_category_probe_and_no_fetcher_and_max_cap(self):
        self.site = {
            "": [folder("root", "年度数据")],
            "root": [folder("f_ind", "工业"), folder("f_fin", "金融")],
            "f_ind": [leaf("t_cig", "卷烟产量")],
            "f_fin": [leaf("t_fin", "贷款")],
        }
        with patch("fetcher.fetch_table", side_effect=AssertionError("must not fetch table data")):
            code, out = self.run_main("--update", "3", "--category", "工业", "--max-requests", "45")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.asked, ["", "root", "f_ind"])
        stats = tree_summary(next(catalog.good_trees("3")))
        self.assertEqual(stats["mode"], "partial")
        self.assertEqual([c["name"] for c in stats["closed_folders"]], ["金融"])
        # 超过 150 或 <=0 直接参数错误返回 2 / Reject out-of-range --max-requests
        for bad in ("0", "151", "-1", "abc"):
            self.assertEqual(self.run_main("--update", "3", "--max-requests", bad)[0], 2)

    def test_failed_folder_keeps_draft_until_resume(self):
        self.site = {
            "": [folder("root", "年度数据")],
            "root": [folder("f1", "工业"), folder("f2", "能源")],
            "f1": [leaf("t1", "表一")], "f2": [leaf("t2", "表二")],
        }

        def fail_f2(method, url, params, **_):
            if params["pid"] == "f2":
                return reply({}, 503)
            return ok(copy.deepcopy(self.site.get(params["pid"], [])))

        self.request.side_effect = fail_f2
        code, _ = self.run_main("--update", "3", "--max-requests", "45")
        self.assertEqual(code, 1)
        self.assertEqual(storage.list_trees("3"), [])
        draft = storage.load_catalog_draft("3")
        self.assertEqual([f["id"] for f in draft["failed_folders"]], ["f2"])
        self.request.side_effect = self.answer
        code2, out2 = self.run_main("--update", "3", "--max-requests", "45", "--resume")
        self.assertEqual(code2, 0, out2)
        self.assertIsNone(storage.load_catalog_draft("3"))
        self.assertEqual({t["id"] for t in tables_in(next(catalog.good_trees("3")))}, {"t1", "t2"})

    def test_catalog_refresh_never_expands_saved_plans(self):
        import updates
        storage.save_tree(crawl_tree("3", categories=CATEGORIES))
        plan = updates.save_plan("核心表", {"tables": ["3:t1"]})
        plan_path = config.HOME / "plans.json"
        before = plan_path.read_bytes()
        # 刷新目录发现工业及全新分类 / Catalog refresh discovers new categories
        self.site["root"].append(folder("f_new", "数字经济"))
        self.site["f_new"] = [leaf("t_new", "数据要素")]
        code, out = self.run_main("--update", "3")
        self.assertEqual(code, 0, out)
        self.assertEqual(plan_path.read_bytes(), before)
        self.assertEqual(updates.list_plans()[0]["tables"], plan["tables"])

    def test_401_403_429_still_stop_immediately_and_save_draft(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                self.request.side_effect = None
                self.request.reset_mock()
                self.request.return_value = reply({}, status)
                code, out = self.run_main("--update", "3", "--max-requests", "45")
                self.assertEqual((code, self.request.call_count), (1, 1))
                self.assertIn("Stopped", out)
                self.assertIsNotNone(storage.load_catalog_draft("3"))
                storage.remove_catalog_draft("3")
                lock.clear_block(lock.read_block())


@unittest.skipUnless(all(p.exists() for p in OLD_FILES.values()), "the old catalog files are not in data/")
class TestRealCatalog(FakeCatalog):
    def test_665_tables(self):
        # 用真实的旧目录搭一个假网站，读回来的 665 张表要和旧目录完全一样
        total = 0
        for code, path in OLD_FILES.items():
            old = json.loads(path.read_text(encoding="utf-8"))
            self.site = {"": []}
            for table in old:
                parent, parts = "", table["path"].split(" / ")
                for depth, name in enumerate(parts, 1):
                    last = depth == len(parts)
                    key = table["id"] if last else table["root_id"] if depth == 1 else " / ".join(parts[:depth])
                    if last:
                        self.site[parent].append(leaf(key, name, explain=table["explain"]))
                    elif key not in self.site:
                        self.site[parent].append(folder(key, name))
                        self.site[key] = []
                    parent = key
            tree = crawl_tree(code)
            with self.subTest(code):
                self.assertEqual({t["id"]: t for t in tables_in(tree)}, {t["id"]: t for t in old})
                self.assertEqual(compare(old_nodes(old), read_nodes(tree)), [])
                self.assertEqual(items_in(tree), self.site)
            total += len(tables_in(tree))
        self.assertEqual(total, 665)


if __name__ == "__main__":
    unittest.main()

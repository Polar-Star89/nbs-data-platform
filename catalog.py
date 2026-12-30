"""
Read the catalog of the website: folders, and the tables inside them.
The response for every folder is saved without any change, so the whole tree can be built again.
By default all categories of every configured database are discovered and recursed automatically.
Legacy snapshots that record a categories list still validate with their original scope.

python catalog.py                           show the saved catalogs and what has changed, no request is sent
python catalog.py --update                  discover and read all databases from the website again (max 150 requests including retries)
python catalog.py --update 3 6              read only these databases again
python catalog.py --update 1 2 3 4 6 --category 工业 --max-requests 45   probe one category with a hard request cap
python catalog.py --update --resume         resume unfinished catalog drafts
"""
import argparse
import contextlib
import itertools
import sys
from collections import deque
from datetime import datetime

import client
from client import Blocked, RequestFailed, StopCrawling, ask, read_response
from config import CATALOG_CATEGORIES, CATALOG_MAX_REQUESTS, DATABASES
from lock import online
from storage import (check_time, list_trees, load_catalog, load_catalog_draft, read_file,
                     remove_catalog_draft, save_catalog_draft, save_tree)


class BatchLimitReached(StopCrawling):
    """
    Raised when the per-run request budget (including retries) is exhausted.
    单批请求上限（含重试）耗尽时抛出，便于保存草稿并干净退出。
    """
    def __init__(self, message, sent=0, remaining=0):
        super().__init__(message)
        self.sent = sent
        self.remaining = remaining


class CatalogIncomplete(RequestFailed):
    """
    Raised when a database crawl finishes its queue but some folders failed.
    队列跑完但仍有失败文件夹时抛出；不发布为正式目录，保留草稿便于续采。
    """
    def __init__(self, message, failed=()):
        super().__init__(message)
        self.failed = list(failed)


@contextlib.contextmanager
def request_budget(limit):
    """
    Enforce a hard cap on client.request_count (retries included) within this block.
    在当前代码块内硬性限制 client.request_count 增量（含重试），退出时恢复原上限。
    """
    if limit is None:
        yield lambda: 0
        return
    start = client.request_count
    old_max = client.MAX_REQUESTS
    client.MAX_REQUESTS = min(old_max, start + limit)
    try:
        yield lambda: client.request_count - start
    finally:
        client.MAX_REQUESTS = old_max


def open_folder(folder_id, code):
    """
    Open a folder and return what is inside, and the record of the request and the response
    打开一个文件夹，返回里面的内容，以及请求和响应的记录。
    """
    return ask("GET", "new/queryIndexTreeAsync", with_record=True, params={"pid": folder_id, "code": code})


def should_open(item, parent, top_id, categories=None):
    """
    The top folder is always opened. When categories is None or "*", every subfolder is opened
    automatically (full recursive discovery). A collection still enforces legacy whitelist snapshots.
    顶层目录始终展开；categories 为 None 或 "*" 时自动发现并递归展开全部子目录；
    传入集合/列表时保持旧快照的白名单校验语义。
    """
    if item["isLeaf"]:
        return False
    if categories is None or categories == "*":
        return True
    return parent != top_id or item["name"].strip() in categories


def check_items(items):
    """
    Check what is inside one folder
    """
    if not isinstance(items, list):
        raise RequestFailed("Unexpected catalog structure")
    for item in items:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("_id", "name")):
            raise RequestFailed("A catalog item has no id or no name")
        # 是表还是文件夹：接受 true/false，也接受意思同样明确的 1/0，其他写法不猜
        if type(item.get("isLeaf")) not in (bool, int) or item["isLeaf"] not in (0, 1):
            raise RequestFailed(f"Not clear if it is a table or a folder: {item['_id']}")
    ids = [item["_id"] for item in items]
    if len(set(ids)) != len(ids):
        raise RequestFailed("The same id is twice in one folder")


def check_top(items):
    if len(items) != 1 or items[0]["isLeaf"]:
        raise RequestFailed("The database should have one top folder")
    return items[0]["_id"]


def _normalize_categories(categories):
    """
    Normalize category filter: None / "*" means auto-discover all; otherwise sorted unique names.
    规范化类别过滤参数：None 或 "*" 表示自动发现全部类别；否则返回排序去重列表。
    """
    if categories is None or categories == "*":
        return None
    cleaned = sorted({c.strip() for c in categories if isinstance(c, str) and c.strip()})
    return cleaned


def _same_scope(draft, categories):
    """
    Check whether a saved draft matches the requested category discovery scope.
    检查已保存草稿的类别范围是否与本次请求一致。
    """
    return draft.get("categories") == _normalize_categories(categories)


def _draft_payload(code, normalized_cats, top_id, folders_map, queue_items, failed_map, seen_ids):
    """
    Build the serializable draft dictionary persisted after every folder request.
    构造每个文件夹请求完成后持久化的草稿字典。
    """
    return {
        "code": code,
        "mode": "all" if normalized_cats is None else "partial",
        "categories": normalized_cats,
        "top_id": top_id,
        "updated_at": datetime.now().isoformat(timespec="microseconds"),
        "folders": list(folders_map.values()),
        "queue": list(queue_items),
        "failed_folders": list(failed_map.values()),
        "seen_ids": sorted(seen_ids),
    }


def crawl_tree(code, categories=None, max_requests=None, resume=False, save_draft=False, budget=None):
    """
    Read the catalog of one database using BFS with optional per-folder draft persistence.
    By default categories=None auto-discovers all top-level categories and recurses without depth limit.
    Any HTTP request (including retries) counts toward max_requests / budget.
    按广度优先读取单个库的目录，支持逐文件夹草稿落盘与断点续采。
    默认 categories=None 自动发现全部类别并无深度限制全递归；重试次数一并计入请求上限。
    """
    normalized_cats = _normalize_categories(CATALOG_CATEGORIES if categories is None else categories)
    if categories is None and CATALOG_CATEGORIES is None:
        normalized_cats = None
    own_budget = budget is None and max_requests is not None
    limit = max_requests if own_budget else (budget["limit"] if budget else None)
    start_sent = client.request_count if budget is None else budget["start"]

    def used_requests():
        return client.request_count - start_sent

    def remaining_requests():
        return None if limit is None else max(0, limit - used_requests())

    folders_map = {}
    failed_map = {}
    seen_ids = set()
    top_id = None
    queue = deque([("", "")])

    if resume:
        draft = load_catalog_draft(code)
        if draft and _same_scope(draft, normalized_cats):
            top_id = draft.get("top_id")
            for entry in draft.get("folders", []):
                folders_map[entry["id"]] = entry
            seen_ids = set(draft.get("seen_ids", [])) | set(folders_map)
            # 重试此前失败的文件夹与未完成的队列节点 / Retry previously failed folders alongside remaining queue
            retry_items = [(f["id"], f.get("path", "")) for f in draft.get("failed_folders", []) if f["id"] not in folders_map]
            pending_items = [(q[0], q[1]) for q in draft.get("queue", []) if q[0] not in folders_map]
            queue = deque(dict.fromkeys(retry_items + pending_items))
            if not queue and "" not in folders_map:
                queue = deque([("", "")])

    def persist():
        if save_draft:
            save_catalog_draft(code, _draft_payload(code, normalized_cats, top_id, folders_map, queue, failed_map, seen_ids))

    def enqueue_children(parent_id, parent_path, items):
        nonlocal top_id
        if parent_id == "":
            top_id = check_top(items)
            child_id = top_id
            child_path = items[0]["name"].strip()
            if child_id in seen_ids and child_id not in folders_map:
                raise RequestFailed(f"Folder appears twice: {child_id}")
            if child_id not in folders_map:
                seen_ids.add(child_id)
                queue.append((child_id, child_path))
            return
        for item in items:
            if should_open(item, parent_id, top_id, normalized_cats):
                child_id = item["_id"]
                child_name = item["name"].strip()
                child_path = f"{parent_path} / {child_name}" if parent_path else child_name
                if parent_id == top_id:
                    print("  Checking:", child_name)
                if child_id in seen_ids:
                    if child_id in folders_map or any(qid == child_id for qid, _ in queue):
                        raise RequestFailed(f"Folder appears twice: {child_id}")
                seen_ids.add(child_id)
                queue.append((child_id, child_path))

    # 若续采草稿里只有已抓文件夹而顶层未建队列，补一次子级扫描 / Rebuild queue edges for resumed folders when needed
    if resume and folders_map and not queue and "" in folders_map and top_id is None:
        top_id = check_top(read_items(folders_map[""]))

    def run_loop():
        while queue:
            folder_id, folder_path = queue[0]
            if folder_id in folders_map:
                queue.popleft()
                continue
            rem = remaining_requests()
            if rem is not None and rem <= 0:
                persist()
                raise BatchLimitReached(
                    f"Request limit reached for database {code}: {used_requests()}/{limit} used (including retries), "
                    f"{len(queue)} folders remaining. Run with --resume to continue.",
                    sent=used_requests(),
                    remaining=len(queue),
                )
            try:
                items, record = open_folder(folder_id, code)
            except Blocked:
                # 401/403/429 或异常响应：立即落盘草稿并原样抛出，绝不吞掉 / Stop immediately on access restriction
                persist()
                raise
            except StopCrawling:
                persist()
                if limit is not None and used_requests() >= limit:
                    raise BatchLimitReached(
                        f"Request limit reached for database {code}: {used_requests()}/{limit} used (including retries), "
                        f"{len(queue)} folders remaining. Run with --resume to continue.",
                        sent=used_requests(),
                        remaining=len(queue),
                    )
                raise
            except RequestFailed as e:
                queue.popleft()
                failed_map[folder_id] = {"id": folder_id, "path": folder_path, "error": str(e)}
                persist()
                print(f"    Folder failed ({folder_path or folder_id or 'root'}): {e}")
                continue
            except KeyboardInterrupt:
                persist()
                raise
            # 结构校验失败（成环、重ID、非法字段等）直接报错拒收 / Reject structural anomalies immediately
            check_items(items)
            queue.popleft()
            failed_map.pop(folder_id, None)
            folders_map[folder_id] = {"id": folder_id, **record}
            seen_ids.add(folder_id)
            enqueue_children(folder_id, folder_path, items)
            persist()

    ctx = request_budget(limit) if own_budget else contextlib.nullcontext()
    with ctx:
        run_loop()

    if failed_map:
        persist()
        names = ", ".join(f"{f['id'] or 'root'} ({f['error']})" for f in list(failed_map.values())[:5])
        raise CatalogIncomplete(
            f"{len(failed_map)} folder(s) failed in database {code}: {names}",
            failed=list(failed_map.values()),
        )

    tree = {
        "code": code,
        "mode": "all" if normalized_cats is None else "partial",
        "fetched_at": datetime.now().isoformat(timespec="microseconds"),
        "categories": normalized_cats,
        "folders": list(folders_map.values()),
    }
    # 用保存的原文再还原一次，还原不了就不保存 / Rebuild from raw saved responses before returning
    try:
        read_nodes(tree)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise RequestFailed(f"The catalog cannot be built again: {e}")
    return tree


def read_items(folder):
    """
    What is inside a saved folder? Use the same rule as client.py: the website must say it was a success.
    读取保存的文件夹内容，规则和 client.py 一样：网站必须说成功。
    """
    check_time(folder["fetched_at"])
    items = read_response(folder["response"])
    check_items(items)
    return items


def read_nodes(tree):
    """
    Turn a saved tree into {id: node}, in the same order as on the website.
    Also check the tree: every folder that should be opened is there, and nothing else.
    A table can be in two folders, then it has two parents and two paths.
    """
    check_time(tree["fetched_at"])
    inside = {folder["id"]: read_items(folder) for folder in tree["folders"]}
    if len(inside) != len(tree["folders"]):
        raise ValueError("a folder is saved twice")
    top_id = check_top(inside[""])
    nodes, used = {}, set()

    def walk(folder_id, path):
        if folder_id in used:
            raise ValueError(f"folder appears twice: {folder_id}")
        if folder_id not in inside:
            raise ValueError(f"folder is not saved: {path}")
        used.add(folder_id)
        for order, item in enumerate(inside[folder_id]):
            key, name = item["_id"], item["name"]
            full = f"{path} / {name.strip()}" if path else name.strip()
            kind = "table" if item["isLeaf"] else "folder"
            opened = should_open(item, folder_id, top_id, tree.get("categories"))
            node = nodes.setdefault(key, {"type": kind, "name": name, "explain": item.get("explain"),
                                          "parents": [], "paths": [], "orders": [], "opened": opened})
            if node["type"] != kind:
                raise ValueError(f"both a table and a folder: {key}")
            if kind == "folder" and node["parents"]:
                raise ValueError(f"folder appears twice: {key}")
            node["parents"].append(folder_id)
            node["paths"].append(full)
            node["orders"].append(order)
            if opened:
                walk(key, full)

    walk("", "")
    if used != set(inside):
        raise ValueError("some folders are not connected to the tree")
    return nodes


def tables_in(tree):
    """
    The tables in a saved tree, each table only once
    """
    nodes = read_nodes(tree)
    root_id = next(iter(nodes))     # 第一个就是最上层的文件夹
    return [{"id": key, "path": node["paths"][0], "explain": node["explain"],
             "code": tree["code"], "root_id": root_id}
            for key, node in nodes.items() if node["type"] == "table"]


def good_trees(code):
    """
    The saved trees of one database that can be used, the newest first.
    They are read one by one, only when they are needed.
    """
    for path in list_trees(code):
        try:
            tree = read_file(path)
            if tree["code"] != code:
                raise ValueError("wrong database")
            read_nodes(tree)
        except Exception as e:      # 坏文件不能用，也不删除，改用前一份
            print(f"Bad catalog file {path.name}: {type(e).__name__}: {e}")
            continue
        yield tree


def load_tables(code):
    """
    The tables of one database from the newest saved catalog, or None if there is none.
    Never go online.
    """
    tree = next(good_trees(code), None)
    # 还没有目录树时，用以前保存的目录
    return tables_in(tree) if tree else load_catalog(code)


def old_nodes(tables):
    """
    The old catalog files only have the tables. The parents are not known.
    """
    nodes = {}
    for t in tables:
        node = nodes.setdefault(t["id"], {"type": "table", "explain": t.get("explain"), "paths": [], "opened": False})
        node["paths"].append(t["path"])
    return nodes


def is_flat(nodes):
    """
    Is it an old catalog without folders?
    """
    return not any("parents" in node for node in nodes.values())


def was_read(parent, path, nodes, other):
    """
    Something is at this place in nodes. Did we also look at this place in other?
    If not, we cannot say that it is new or gone.
    """
    if is_flat(nodes) or is_flat(other):
        # 旧目录不知道上级，只能按路径里的类别名称判断
        category = path.split(" / ")[:2]
        if is_flat(other):
            return any(p.split(" / ")[:2] == category for n in other.values() for p in n["paths"])
        return not any(n["type"] == "folder" and not n["opened"] and p.split(" / ") == category
                       for n in other.values() for p in n["paths"])
    if parent == "":
        return True
    if parent in other:
        # 文件夹变成了表：里面的东西肯定不在了
        return other[parent]["opened"] or other[parent]["type"] == "table"
    # 上级文件夹在另一份里也没有：再往上找
    return all(was_read(*place, nodes, other) for place in places(nodes[parent]))


def places(node):
    """
    Where is it? A list of (parent, path), the parent is None in an old catalog.
    """
    return list(zip(node.get("parents", [None] * len(node["paths"])), node["paths"]))


def compare(old, new):
    """
    What is different between two catalogs? Return a list of (what, type, id, text).
    An old catalog without folders can only be the first one, then only tables are compared.
    """
    flat = is_flat(old)
    found = []
    for key, node in new.items():
        if key not in old and not (flat and node["type"] == "folder"):
            # 每个位置以前都看过、都没有它，才能说是新增
            known = all(was_read(*place, new, old) for place in places(node))
            found.append(("added" if known else "read for the first time", node["type"], key, node["paths"][0]))
    for key, node in old.items():
        if key not in new:
            known = all(was_read(*place, old, new) for place in places(node))
            found.append(("removed" if known else "not read this time", node["type"], key, node["paths"][0]))
            continue
        for field in ("type", "name", "explain"):
            if field in node and node[field] != new[key][field]:
                found.append((f"{field} changed", node["type"], key, f"{node[field]} -> {new[key][field]}"))
        # 位置：只比较两份目录都看过的地方
        before = [place for place in places(node) if was_read(*place, old, new)]
        after = [place for place in places(new[key]) if was_read(*place, new, old)]
        for n, what in enumerate(["parents", "paths"]):
            a, b = (sorted(place[n] for place in side) for side in (before, after)) if n or not flat else ([], [])
            if a != b:
                everywhere = " -> ".join(str([place[n] for place in places(x)]) for x in (node, new[key]))
                found.append((f"{what} changed", node["type"], key, everywhere))
    # 顺序：只看两边都有的，免得多一张表后面全算变化
    if not flat:
        for folder in [k for k in ["", *old] if k == "" or k in new]:
            before, after = (sorted((n["orders"][n["parents"].index(folder)], k)
                                    for k, n in side.items() if folder in n["parents"]) for side in (old, new))
            before, after = [k for _, k in before], [k for _, k in after]
            if [k for k in before if k in after] != [k for k in after if k in before]:
                found.append(("order changed", "folder", folder, old[folder]["paths"][0] if folder else "top"))
    return found


def tree_summary(tree, draft=None):
    """
    Summarize opened/closed/empty/failed folders and duplicate table mounts in a saved tree.
    统计目录树中已展开/未读/空/失败文件夹与多父重复挂载表信息。
    """
    nodes = read_nodes(tree)
    inside = {parent for n in nodes.values() for parent in n["parents"]}
    folders = [(k, n) for k, n in nodes.items() if n["type"] == "folder"]
    tables = [(k, n) for k, n in nodes.items() if n["type"] == "table"]
    closed = [{"id": k, "name": n["name"].strip(), "path": n["paths"][0]} for k, n in folders if not n["opened"]]
    empty = [{"id": k, "name": n["name"].strip(), "path": n["paths"][0]} for k, n in folders if n["opened"] and k not in inside]
    duplicates = [{"id": k, "name": n["name"].strip(), "paths": n["paths"], "count": len(n["parents"])}
                  for k, n in tables if len(n["parents"]) > 1]
    failed = list((draft or {}).get("failed_folders", []))
    pending = len((draft or {}).get("queue", []))
    return {
        "mode": "all" if tree.get("categories") is None else "partial",
        "opened_folders": sum(1 for _, n in folders if n["opened"]),
        "closed_folders": closed,
        "empty_folders": empty,
        "failed_folders": failed,
        "pending_folders": pending,
        "table_count": sum(len(n["parents"]) for _, n in tables),
        "unique_table_count": len(tables),
        "duplicate_tables": duplicates,
    }


def show(code):
    """
    Show the newest saved catalog of one database and what has changed
    """
    name = DATABASES[code][0]
    trees, old = list(itertools.islice(good_trees(code), 2)), load_catalog(code)
    draft = load_catalog_draft(code)
    if not trees:
        print(f"{name}: no tree is saved" + (f", the old catalog has {len(old)} tables" if old else ""))
        if draft:
            print(f"    draft: {len(draft.get('folders', []))} folders saved, {len(draft.get('queue', []))} pending, {len(draft.get('failed_folders', []))} failed")
        return
    nodes = read_nodes(trees[0])
    stats = tree_summary(trees[0], draft)
    closed = [f["name"] for f in stats["closed_folders"]]
    empty = [f["path"] for f in stats["empty_folders"]]
    print(f"{name}: {stats['unique_table_count']} unique tables ({stats['table_count']} mounts), "
          f"{stats['opened_folders']} opened folders, mode={stats['mode']}, read at {trees[0]['fetched_at']}")
    print(f"    {len(closed)} folders not opened:", ", ".join(closed) or "none")
    if empty:
        print(f"    {len(empty)} empty folders:", ", ".join(empty))
    if stats["duplicate_tables"]:
        print(f"    {len(stats['duplicate_tables'])} duplicate-mounted tables")
    if stats["failed_folders"] or stats["pending_folders"]:
        print(f"    draft: {stats['pending_folders']} pending, {len(stats['failed_folders'])} failed")
    if len(trees) > 1:
        before, changes = trees[1]["fetched_at"], compare(read_nodes(trees[1]), nodes)
    elif old:
        before, changes = "the old catalog file", compare(old_nodes(old), nodes)
    else:
        return
    print(f"    {len(changes)} changes since {before}")
    for change in changes:
        print("       ", *change)


def update(codes, categories=None, max_requests=CATALOG_MAX_REQUESTS, resume=False):
    """
    Read these databases from the website again. Old files are kept.
    Return how many failed or stopped incomplete. Never calls fetcher.py.
    从网站重新读取指定库的目录，旧文件保留；返回失败或未完成库数，绝不触发表内采数。
    """
    fails = 0
    budget = {"start": client.request_count, "limit": max_requests}
    with request_budget(max_requests):
        for code in codes:
            print("Reading catalog:", DATABASES[code][0])
            try:
                with online():        # 有采集任务在运行时不能更新目录 / not while a task is running
                    tree = crawl_tree(code, categories=categories, resume=resume, save_draft=True, budget=budget)
                    save_tree(tree)
                    remove_catalog_draft(code)
            except BatchLimitReached as e:
                print(f"    Paused: {e}")
                fails += 1
                break
            except RequestFailed as e:
                fails += 1
                print("    Failed, nothing is saved:", e)
                continue
            show(code)
    return fails


def get_tables():
    """
    Return all tables to crawl.
    The catalog is saved, so next time it is read from the file.
    返回要抓的全部表。目录会保存，下次直接读文件。
    """
    all_tables = []
    for code, (name, _, _) in DATABASES.items():
        tables = load_tables(code)
        if tables is None:
            print("Reading catalog:", name)
            with online():
                tree = crawl_tree(code)
            tables = tables_in(tree)
            save_tree(tree)
        print(f"{name}: {len(tables)} tables")
        all_tables += tables
    return all_tables


def saved_tables():
    """
    Return the tables in the saved catalogs. Never go online.
    """
    return [table for code in DATABASES for table in load_tables(code) or []]


def _positive_cap(text):
    """
    Parse --max-requests ensuring 1 <= value <= CATALOG_MAX_REQUESTS (retries included).
    解析 --max-requests，确保在 1 到 150 之间（含重试）。
    """
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text} is not a whole number")
    if not 1 <= value <= CATALOG_MAX_REQUESTS:
        raise argparse.ArgumentTypeError(f"max-requests must be between 1 and {CATALOG_MAX_REQUESTS}")
    return value


def main():
    parser = argparse.ArgumentParser(prog="catalog.py", allow_abbrev=False,
                                     description="Show the saved catalogs. No request is sent without --update.")
    parser.add_argument("--update", metavar="DATABASE", nargs="*", choices=list(DATABASES),
                        help="read the catalog from the website again, all databases or only these: "
                             + ", ".join(DATABASES))
    parser.add_argument("--category", metavar="NAME", nargs="+",
                        help="optional probe mode: only open these top-level categories (default opens all)")
    parser.add_argument("--max-requests", type=_positive_cap, default=CATALOG_MAX_REQUESTS,
                        help=f"maximum HTTP requests including retries (1-{CATALOG_MAX_REQUESTS}, default {CATALOG_MAX_REQUESTS})")
    parser.add_argument("--resume", action="store_true",
                        help="resume unfinished catalog drafts from data/catalog_drafts")
    args = parser.parse_args()
    if args.update is None:
        if args.category or args.resume:
            parser.error("--category and --resume require --update")
        for code in DATABASES:
            show(code)
        return 0
    try:
        codes = list(dict.fromkeys(args.update)) or list(DATABASES)
        return 1 if update(codes, categories=args.category, max_requests=args.max_requests, resume=args.resume) else 0
    except (StopCrawling, OSError) as e:
        print("Stopped:", e)
    except KeyboardInterrupt:
        print("\nStopped. Finished databases and drafts are saved.")
    return 1


if __name__ == "__main__":
    sys.exit(main())

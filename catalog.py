"""
Read the catalog of the website: folders, and the tables inside them.
The response for every folder is saved without any change, so the whole tree can be built again.
Only the folders in CATEGORIES are opened. The others are still in the tree, marked as not opened.

python catalog.py               show the saved catalogs and what has changed, no request is sent
python catalog.py --update      read all databases from the website again
python catalog.py --update 3 6  read only these databases again
"""
import argparse
import itertools
import sys
from datetime import datetime

from client import RequestFailed, StopCrawling, ask, read_response
from config import CATEGORIES, DATABASES
from lock import online
from storage import check_time, list_trees, load_catalog, read_file, save_tree


def open_folder(folder_id, code):
    """
    Open a folder and return what is inside, and the record of the request and the response
    打开一个文件夹，返回里面的内容，以及请求和响应的记录。
    """
    return ask("GET", "new/queryIndexTreeAsync", with_record=True, params={"pid": folder_id, "code": code})


def should_open(item, parent, top_id, categories):
    """
    The top folder is always opened. Inside it only the chosen categories, and everything below them.
    """
    if item["isLeaf"]:
        return False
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


def crawl_tree(code):
    """
    Read the catalog of one database. If anything fails, nothing is returned.
    """
    folders = []        # 每打开一个文件夹记一条，保存网站返回的原文，一个字都不改
    opened = set()

    def read(folder_id):
        # 同一个文件夹出现两次，可能会一直绕圈，所以停下来
        if folder_id in opened:
            raise RequestFailed(f"Folder appears twice: {folder_id}")
        opened.add(folder_id)
        items, record = open_folder(folder_id, code)
        check_items(items)
        folders.append({"id": folder_id, **record})
        return items

    def read_all(folder_id, top_id):
        for item in read(folder_id):
            if should_open(item, folder_id, top_id, CATEGORIES):
                if folder_id == top_id:
                    print("  Checking:", item["name"].strip())
                read_all(item["_id"], top_id)

    top_id = check_top(read(""))
    read_all(top_id, top_id)
    tree = {"code": code, "fetched_at": datetime.now().isoformat(timespec="microseconds"),
            "categories": sorted(CATEGORIES), "folders": folders}
    # 用保存的原文再还原一次，还原不了就不保存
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
            opened = should_open(item, folder_id, top_id, tree["categories"])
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


def show(code):
    """
    Show the newest saved catalog of one database and what has changed
    """
    name = DATABASES[code][0]
    trees, old = list(itertools.islice(good_trees(code), 2)), load_catalog(code)
    if not trees:
        print(f"{name}: no tree is saved" + (f", the old catalog has {len(old)} tables" if old else ""))
        return
    nodes = read_nodes(trees[0])
    folders = [n for n in nodes.values() if n["type"] == "folder"]
    closed = [n["name"].strip() for n in folders if not n["opened"]]
    inside = {parent for n in nodes.values() for parent in n["parents"]}
    empty = [n["paths"][0] for k, n in nodes.items() if n["opened"] and k not in inside]
    print(f"{name}: {len(nodes) - len(folders)} tables, {len(folders)} folders, read at {trees[0]['fetched_at']}")
    print(f"    {len(closed)} folders not opened:", ", ".join(closed) or "none")
    if empty:
        print(f"    {len(empty)} empty folders:", ", ".join(empty))
    if len(trees) > 1:
        before, changes = trees[1]["fetched_at"], compare(read_nodes(trees[1]), nodes)
    elif old:
        before, changes = "the old catalog file", compare(old_nodes(old), nodes)
    else:
        return
    print(f"    {len(changes)} changes since {before}")
    for change in changes:
        print("       ", *change)


def update(codes):
    """
    Read these databases from the website again. Old files are kept.
    Return how many failed.
    从网站重新读取这些库的目录，旧文件保留，返回失败了几个。
    """
    fails = 0
    for code in codes:
        print("Reading catalog:", DATABASES[code][0])
        try:
            with online():        # 有采集任务在运行时不能更新目录 / not while a task is running
                save_tree(crawl_tree(code))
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


def main():
    parser = argparse.ArgumentParser(prog="catalog.py", allow_abbrev=False,
                                     description="Show the saved catalogs. No request is sent without --update.")
    parser.add_argument("--update", metavar="DATABASE", nargs="*", choices=list(DATABASES),
                        help="read the catalog from the website again, all databases or only these: "
                             + ", ".join(DATABASES))
    args = parser.parse_args()
    if args.update is None:
        for code in DATABASES:
            show(code)
        return 0
    try:
        return 1 if update(list(dict.fromkeys(args.update)) or list(DATABASES)) else 0
    except (StopCrawling, OSError) as e:
        print("Stopped:", e)
    except KeyboardInterrupt:
        print("\nStopped. Databases that are finished are saved.")
    return 1


if __name__ == "__main__":
    sys.exit(main())

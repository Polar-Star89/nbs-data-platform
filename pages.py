"""
What the pages show: the numbers of the first page, the original tables, and the settings.
Everything comes from the saved files, nothing here asks the website.
网页要显示的内容：首页统计、原表预览和系统设置。全部来自已保存的文件，不联网。
"""
import contextlib
import functools
import os
import sqlite3
from datetime import datetime

import catalog
import client
import config
import index
import original
import service
import storage
import tasks
from clean import parse_period
from config import DATABASES, data_folder, request_waits
from fetcher import is_blank, is_special
from overview import build_overview
from preview import filter_rows, preview_table
from schedules import diff_revision_values
from service import ServiceError
from settings import SettingsStore

OLD = "old"             # data/raw 里的旧文件没有版本号 / the old files have no version
GRID_PERIODS = 12       # 表格视图一页显示几个期间 / periods on one page of the grid
MAX_CHANGES = 200       # 版本差异最多列出几处，总数照实显示 / how many changes are listed, the total is always given


def _db_table_meta():
    """
    Read imported table keys and latest valid period from the local SQLite database in read-only mode.
    只读查询本地 SQLite 数据库中的已入库表清单和最新有效期间，绝不联网或建库。
    """
    db_path = storage.DATA / config.DB_FILE.name
    imported, periods = set(), {}
    if not db_path.exists():
        return imported, periods
    try:
        with contextlib.closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            for source, table_id in conn.execute("SELECT source, table_id FROM source_tables"):
                imported.add((source, table_id))
            for source, table_id, period in conn.execute(
                "SELECT source, table_id, MAX(period_std) FROM data_values WHERE status = 'valid' GROUP BY source, table_id"
            ):
                if period:
                    periods[(source, table_id)] = period
    except (sqlite3.Error, OSError):
        pass
    return imported, periods


@functools.lru_cache(maxsize=500)
def _archive_latest_period(code, table_id, root_id, version, stamp):
    """
    Find the latest non-blank period from a locally saved version or legacy raw file (cached).
    从本地归档版本或旧 raw 文件提取最新非空期间（按版本签名缓存，不联网）。
    """
    table = {"code": code, "id": table_id, "root_id": root_id, "path": None}
    try:
        if version == OLD:
            doc = storage.read_file(storage.table_file(table))
        else:
            doc = storage.load_version(storage.table_folder(table) / version)
    except Exception:
        return None
    codes = set()
    for batch in doc.get("results", []):
        for period in batch:
            pcode = period.get("code")
            if pcode and any(not is_blank(v.get("value")) and not is_special(v.get("value")) for v in period.get("values", [])):
                codes.add(pcode)
    if not codes:
        return None
    best = max(codes)
    return parse_period(best)[0] or best


def local_table_meta(tables):
    """
    Return {(code, table_id): {"archived", "imported", "completeness", "latest_period"}} purely from local files.
    纯离线汇总每张表的本地状态（归档、入库、完整性、最新数据期），绝不为 latest_period 发任何联网请求。
    """
    imported_keys, db_periods = _db_table_meta()
    result = {}
    with contextlib.closing(index.open_index()) as conn:
        for table in tables:
            key = (table["code"], table["id"])
            row = index.table_status(conn, table)
            archived = False
            completeness = None
            latest = db_periods.get(key)
            version_name = None
            stamp = None
            if row:
                archived = True
                completeness = "failed" if row["problem"] else row["status"]
                version_name = row["version"]
                folder = storage.table_folder(table) / version_name
                if folder.is_dir() and not row["problem"]:
                    stamp = index.signature(folder)
            else:
                path = storage.table_file(table)
                if path.exists():
                    archived = True
                    stat = path.stat()
                    report = service.old_file_status(*key, table["root_id"], stat.st_size, stat.st_mtime_ns)
                    completeness = report["status"]
                    version_name = OLD
                    stamp = (stat.st_size, stat.st_mtime_ns)
            if latest is None and archived and version_name and stamp is not None:
                latest = _archive_latest_period(key[0], key[1], table.get("root_id"), version_name, stamp)
            result[key] = {
                "archived": archived,
                "imported": key in imported_keys,
                "completeness": completeness,
                "latest_period": latest,
            }
    return result


# ---- 首页 / the first page ----

def with_zone(text):
    """
    The files have the local time without a zone, the overview wants the zone
    文件里的时间是没写时区的本机时间，统计模块要求写明时区。
    """
    return datetime.fromisoformat(text).astimezone().isoformat() if text else None


def version_records(tables):
    """
    Every finished version of these tables, and whether it is the one we use now
    这些表抓完的全部版本，以及现在用的是哪一个。
    """
    records = []
    with contextlib.closing(index.open_index()) as conn:
        for table in tables:
            key = (table["code"], table["id"])
            found = []
            # 先让索引跟上最新的文件 / first bring the index up to date
            newest = index.table_status(conn, table)
            if newest:
                names = [folder.name for folder in storage.list_versions(table)]
                rows = conn.execute("SELECT version, status, problem, fetched_at FROM versions "
                                    "WHERE source = ? AND table_id = ? ORDER BY version DESC", key).fetchall()
                found = [(version, "failed" if problem else status, time) for version, status, problem, time in rows if version in names]
                if newest["version"] not in names:      # 正在用的版本不见了 / the version in use is gone
                    found.insert(0, (newest["version"], "failed", None))
            path = storage.table_file(table)
            if path.exists():
                stat = path.stat()
                report = service.old_file_status(*key, table["root_id"], stat.st_size, stat.st_mtime_ns)
                found.append((OLD, report["status"], report["fetched_at"]))
            records += [{"db_id": key[0], "table_id": key[1], "version_id": version, "completeness": status,
                         "saved_at": with_zone(time), "is_active": n == 0} for n, (version, status, time) in enumerate(found)]
    return records


def task_record(task):
    """
    One task in the words of overview.py. A finished task with failed tables is "partial_failed".
    换成 overview.py 用的说法。做完但有失败的表，算 partial_failed。
    """
    status = {tasks.FINISHED: "partial_failed" if task["failed"] else "completed", tasks.INTERRUPTED: "failed"}
    return {"task_id": task["id"], "status": status.get(task["status"], task["status"]), "mode": "refresh" if task["refresh"] else "fill",
            "total_tables": task["total"], "completed_tables": task["good"] + task["failed"],
            "updated_at": with_zone(task["finished_at"] or task["started_at"] or task["created_at"])}


def overview():
    """
    The numbers of the first page. Every table of the catalog is counted once.
    首页统计，目录里的每张表只算一次。
    """
    tables = catalog.saved_tables()
    records = version_records(tables)
    good = [r["saved_at"] for r in records if r["saved_at"] and r["completeness"] != "failed"]
    # 首页任务列表用 service.list_tasks，不把已退出任务的残留 running 算成运行中
    # use service.list_tasks so a stale running status of an exited program is never counted as active
    return {**build_overview([{"db_id": t["code"], "table_id": t["id"]} for t in tables], records,
                             [task_record(t) for t in service.list_tasks(1000)], recent_limit=8),
            # 最近一次成功保存，不管能不能证明完整 / the last good save, also when nobody can prove that it is complete
            "latest_saved_at": max(good, key=datetime.fromisoformat, default=None)}


# ---- 原始数据 / the original tables ----

def older_tables(code):
    """
    The tables of the older catalogs. They may not be on the website any more, but the saved data can still be read.
    以前目录里的表。网站可能已经下线，但保存过的数据仍然能看。
    """
    for tree in catalog.good_trees(code):
        yield from catalog.tables_in(tree)
    yield from storage.load_catalog(code) or []


def find_table(key):
    """
    The table with this key, from the newest catalog that has it
    按 key 找表，从最新的目录往前找。
    """
    code, _, table_id = key.partition(":")
    table = next((t for t in older_tables(code) if t["id"] == table_id), None) if code in DATABASES else None
    if table is None:
        raise ServiceError("UNKNOWN_TABLE", "table", f"Not in any saved catalog: {key}")
    return table


def saved_tables():
    """
    Every table that has something saved. gone: it is not in the newest catalog.
    所有保存过数据的表。gone 表示最新的目录里已经没有它。
    """
    found = []
    for code in DATABASES:
        now = {t["id"] for t in catalog.load_tables(code) or []}
        tables = {}
        for table in older_tables(code):
            if storage.list_versions(table) or storage.table_file(table).exists():
                tables.setdefault(table["id"], table)
        found += [{"key": f"{code}:{t['id']}", "path": t["path"], "gone": t["id"] not in now} for t in tables.values()]
    return found


def read_version(key, version):
    """
    One version of a table. The last few are kept in memory, as long as their files do not change.
    读一个版本。最近看过的留在内存里，文件变了就重新读。
    """
    table = find_table(key)
    if version == OLD and storage.table_file(table).exists():
        stat = storage.table_file(table).stat()
        stamp = (stat.st_size, stat.st_mtime_ns)
    elif version in {folder.name for folder in storage.list_versions(table)}:
        stamp = index.signature(storage.table_folder(table) / version)
    else:
        raise ServiceError("UNKNOWN_VERSION", "version", f"Table {key} has no version {version}")
    return build_rows(key, version, stamp)


@functools.lru_cache(maxsize=2)
def build_rows(key, version, stamp):
    """
    Return (view of original.py, table for preview.py). A cell that the website did not send gets no row,
    so it is never mixed up with an empty value.
    返回 original.py 的结果和 preview.py 要的格式。网站没给的单元格不生成行，不会和空值混在一起。
    """
    view = service.read_table(key, version, find_table(key))
    names = {x["code"]: x["name"] for x in view["periods"]}

    def row(indicator, area, period, value):
        return {"indicator_id": indicator["id"], "indicator_name": indicator["name"], "unit": indicator["unit"],
                "area_code": area and area["code"], "area_name": area and area["chinese"],
                "period_code": period, "period_name": names[period], "value": value}
    rows = [row(i, a, p["code"], view["cells"][i["id"], a["code"], p["code"]])
            for i in view["indicators"] for a in view["areas"] for p in view["periods"] if (i["id"], a["code"], p["code"]) in view["cells"]]
    by_id = {i["id"]: i for i in view["indicators"]}
    # 网站没写明地区的值单独列在最后 / values without an area come last
    rows += [row(by_id[i], None, period, value) for i, period, value in view["no_area"]]
    code, table_id = key.split(":", 1)
    return view, {
        "db_id": code, "table_id": table_id, "table_name": view["path"].split(" / ")[-1], "version_id": version,
        "source": {"database": DATABASES[code][0], "path": view["path"], "fetched_at": view["fetched_at"]},
        "headers": [{k: i[k] for k in ("id", "name", "unit", "parts", "decimals")} for i in view["indicators"]],
        "annotations": {"table": view["explain"],
                        "indicators": [{"name": i["name"], "notes": [n for n in i["notes"] if n]} for i in view["indicators"] if any(i["notes"])]},
        "rows": rows,
    }


def preview(key, version, **choice):
    """
    One page of a table, value by value. choice: periods, areas, indicators, keyword, page, page_size.
    逐个数值地看一张表的一页，可以按期间、地区、指标和关键字筛选。
    """
    return preview_table(read_version(key, version)[1], **choice)


def grid(key, version, area=None, periods=None, indicators=None, keyword=None, page=1):
    """
    The table as on the website: one row for each indicator, one column for each period, for one area.
    A cell is None if the website did not send it, and "" if it sent an empty value.
    Periods without any value in this area are not shown, empty_periods says how many.
    keyword: the same rule as in preview(): names, codes and values. Only rows and periods with a match are shown.
    found: how many cells match in the periods that are listed. total_cells: all cells of this area.
    像网站一样显示：一行一个指标，一列一个期间，一次看一个地区。None 表示网站没给这个格子，"" 表示给了空值。
    这个地区整列都没有数值的期间不显示，empty_periods 是没显示的列数。
    keyword 的规则和 preview() 一样，查名称、编号和数值，只显示有命中的行和期间。
    found 是列出的期间里命中的格子数，total_cells 是这个地区的全部格子数。
    """
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ServiceError("WRONG_TYPE", "page", "page must be a number, 1 or more")
    view, table = read_version(key, version)
    areas = [a["code"] for a in view["areas"]]
    if area is not None and area not in areas:
        raise ServiceError("UNKNOWN_AREA", "area", f"There is no area {area} in this table")
    area = area or next(iter(areas), None)
    cells = view["cells"]
    chosen = [p for p in view["periods"] if not periods or p["code"] in periods]
    filled = [p for p in chosen if any(not is_blank(cells.get((i["id"], area, p["code"]))) for i in view["indicators"])]
    empty = len(chosen) - len(filled)
    rows = [i for i in view["indicators"] if not indicators or i["id"] in indicators]
    active, matched = filter_rows(table, periods, area and [area], indicators, keyword)
    if "keyword" in active:
        rows = [i for i in rows if i["id"] in {m["indicator_id"] for m in matched}]
        filled = [p for p in filled if p["code"] in {m["period_code"] for m in matched}]
    listed = {p["code"] for p in filled}
    shown = filled[(page - 1) * GRID_PERIODS:page * GRID_PERIODS]
    return {"area": area, "page": page, "total_pages": -(-len(filled) // GRID_PERIODS), "periods": shown,
            "total_periods": len(filled), "empty_periods": empty,
            "found": sum(m["period_code"] in listed for m in matched), "total_cells": sum(r["area_code"] == area for r in table["rows"]),
            "total_indicators": len(view["indicators"]),
            "rows": [{"id": i["id"], "name": i["name"], "unit": i["unit"], "cells": [cells.get((i["id"], area, p["code"])) for p in shown]}
                     for i in rows]}


def version_changes(key, old, new):
    """
    What is different between two versions of a table: new cells, cells that are gone, and changed values
    一张表两个版本之间的差别：新增、消失和改动的数值。
    """
    views = [read_version(key, version)[0] for version in (old, new)]
    names = {}
    for view in views:
        for side, field in (("indicators", "id"), ("areas", "code"), ("periods", "code")):
            names.update({(side, x[field]): x.get("chinese") or x["name"] for x in view[side]})
    records = [[{"indicator_id": i, "area_code": a, "period_code": p, "value": value} for (i, a, p), value in view["cells"].items()]
               for view in views]
    result = diff_revision_values(*records)

    def named(cell):
        return {**cell, "indicator": names["indicators", cell["indicator_id"]], "area": names["areas", cell["area_code"]],
                "period": names["periods", cell["period_code"]]}
    return {"old": {"version": old, "fetched_at": views[0]["fetched_at"]}, "new": {"version": new, "fetched_at": views[1]["fetched_at"]},
            "summary": result["summary"], "listed": MAX_CHANGES,
            **{kind: [named(cell) for cell in result[f"{kind}_cells"][:MAX_CHANGES]] for kind in ("added", "removed", "revised")}}


# ---- 系统设置 / settings ----

def settings_store():
    """
    The settings are always in the folder of the project, also when the data is somewhere else
    设置总是放在项目自己的文件夹里，数据换了地方也一样。
    """
    return SettingsStore(config.HOME / "settings.json")


def show_settings(saved=None):
    """
    The saved settings, and the folder that this program uses now. A new folder is used after the next start.
    已保存的设置，和程序现在使用的数据文件夹。新文件夹在下次启动后使用。
    """
    saved = saved or settings_store().load()
    return {**saved.to_dict(), "folder_now": str(storage.DATA), "folder_next": str(data_folder(saved)),
            "needs_restart": data_folder(saved) != storage.DATA.resolve()}


def save_settings(changes):
    """
    Save some settings. They are used by the tasks that start later. No file is moved or deleted.
    保存设置，只影响以后开始的任务，不移动、不删除任何文件。
    """
    if isinstance(changes.get("storage_dir"), str) and changes["storage_dir"].strip() and "\0" not in changes["storage_dir"]:
        place = config.PROJECT / os.path.expanduser(changes["storage_dir"].strip())
        while not place.exists() and place != place.parent:
            place = place.parent
        if not place.is_dir() or not os.access(place, os.W_OK):
            raise ServiceError("INVALID_STORAGE_DIR", "storage_dir", f"Nothing can be saved in {changes['storage_dir']}")
    return show_settings(settings_store().update(changes))


def reset_settings():
    """
    Back to the defaults. This also works if the file is damaged.
    恢复默认设置，设置文件坏了也能用。
    """
    return show_settings(settings_store().reset_defaults())


def use_settings():
    """
    Called before a task starts, so the next task uses the newest settings
    每个任务开始之前调用，让它使用最新的设置。
    """
    saved = settings_store().load()
    client.WAIT, client.RETRY_WAITS = request_waits(saved)
    tasks.log_settings.update(to_file=saved.log_to_file, level=saved.log_level)

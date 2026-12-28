"""
Save the clean rows into a SQLite database

Every value has a status:
valid    this is the newest value we have
pending  please check: the newest file has something we cannot use here,
         or a file of the whole table does not mention this value
expired  the source clearly says there is no value now: it is empty,
         or the indicator is no longer in the whole table.
         It stays expired until the source gives a number or something unusable.
A partial file never changes values it does not mention. If it has something
without a clear area, that is only written to the problems table.
Old values are never deleted. Changes are kept in value_history.
"""
import json
import sqlite3
import sys
from datetime import datetime

from catalog import saved_tables
from clean import clean_table, parse_period, units_to_check
from completeness import describe_missing, find_missing
from config import DB_FILE, NATION, PROVINCES
from fetcher import find_covered, known_areas
from progress import log
from storage import get_digest, keep_conflict, load_checked

# source 和 table_id 都在主键里，不同库、不同表不会互相覆盖
TABLES = {
    # 每张来源表最近一次导入。digest 是内容指纹，mode 是 full（整表）或 partial（局部），
    # full_at 是最近一次整表导入的时间
    "source_tables": """
        source TEXT, table_id TEXT, path TEXT, fetched_at TEXT, digest TEXT, mode TEXT, full_at TEXT,
        PRIMARY KEY (source, table_id)""",
    # 地区编号对应的名称。level 是 nation（全国）或 province（省级），两者分开
    "areas": """
        area TEXT PRIMARY KEY, name TEXT UNIQUE, level TEXT""",
    # 每个指标最新一期的名称和单位
    "indicators": """
        source TEXT, table_id TEXT, indicator_id TEXT, name TEXT, unit TEXT,
        PRIMARY KEY (source, table_id, indicator_id)""",
    # period 是来源的原码，period_std 是标准写法，frequency 是 year、quarter 或 month。
    # 名称和单位跟着每个值走，因为以后可能会变，旧值要保留当时的单位。
    # unit 是网站写的单位，unit_std 是它的实际意思，为空表示要人工核对，原因写在 unit_note
    "data_values": """
        source TEXT, table_id TEXT, indicator_id TEXT, area TEXT, period TEXT,
        period_std TEXT, frequency TEXT,
        name TEXT, unit TEXT, unit_std TEXT, unit_note TEXT, value REAL, status TEXT, updated_at TEXT,
        PRIMARY KEY (source, table_id, indicator_id, area, period),
        FOREIGN KEY (source, table_id, indicator_id)
            REFERENCES indicators (source, table_id, indicator_id),
        FOREIGN KEY (area) REFERENCES areas (area)""",
    # 名称、单位、数值或状态变化之前的样子
    "value_history": """
        source TEXT, table_id TEXT, indicator_id TEXT, area TEXT, period TEXT,
        name TEXT, unit TEXT, unit_std TEXT, unit_note TEXT, value REAL, status TEXT, updated_at TEXT, changed_at TEXT""",
    # 不能用的值，保留原文和原因
    "problems": """
        source TEXT, table_id TEXT, indicator_id TEXT, area TEXT, period TEXT,
        raw_value TEXT, reason TEXT, fetched_at TEXT""",
    # 来源没有返回的位置，一个指标、一个地区、一期占一行，补上一个就去掉一个。
    # reason 是 completeness.py 里的说法：已停更或超出声明范围、还没到期、应有但缺失
    # one row for each cell that the website did not return. reason is one of the kinds in completeness.py
    "missing_parts": """
        source TEXT, table_id TEXT, period TEXT, indicator_id TEXT, area TEXT, reason TEXT,
        PRIMARY KEY (source, table_id, period, indicator_id, area)""",
}


class WrongDatabase(Exception):
    """
    The database file has another structure
    """


class Conflict(ValueError):
    """
    Two files have the same time but different content
    """


def needs_reason(conn):
    """
    Did an older program make missing_parts, without the last column reason? Everything else must be the same.
    missing_parts 是不是旧程序建的，只少最后一列 reason？其他都要一样。
    """
    columns = [row[1:] for row in conn.execute("PRAGMA table_info(missing_parts)")]
    return columns == [(name, "TEXT", 0, None, key) for key, name in enumerate(("source", "table_id", "period", "indicator_id", "area"), 1)]


def check_structure(conn, complete=False):
    """
    Stop if the database was made by another version. Nothing is changed.
    complete=True: all tables must be there already.
    """
    model = sqlite3.connect(":memory:")
    missing = []
    for name, columns in TABLES.items():
        model.execute(f"CREATE TABLE {name} ({columns})")
        # 比较列和外键
        old, new = ([c.execute(f"PRAGMA {info}({name})").fetchall() for info in ("table_info", "foreign_key_list")]
                    for c in (conn, model))
        if not old[0]:
            missing.append(name)
        elif old != new and not (name == "missing_parts" and needs_reason(conn)):
            model.close()
            raise WrongDatabase(f"Table {name} has an old structure. Nothing was changed. "
                                "Please move the old database file away, then run again.")
    model.close()
    # 先确认没有旧结构，再说缺表，免得提示互相矛盾
    if complete and missing:
        raise WrongDatabase(f"Table {missing[0]} is missing. Please run python database.py first.")


def create_tables(conn):
    """
    Create the tables if they do not exist, and fill in the area names
    """
    check_structure(conn)
    if needs_reason(conn):      # 只加一列，原有的行都不动，原因在下次导入时填上 / only one more column, the reasons are filled in by the next import
        conn.execute("ALTER TABLE missing_parts ADD COLUMN reason TEXT")
    for name, columns in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {name} ({columns})")
    # 名单来自 config.py，重复运行结果一样
    with conn:
        for level, areas in (("nation", NATION), ("province", PROVINCES)):
            conn.executemany("INSERT OR REPLACE INTO areas VALUES (?, ?, ?)",
                             [(x["value"], x["text"], level) for x in areas])


def check_time(conn, table, doc, mode):
    """
    A file must be newer than the database, or be the same file again
    """
    last = conn.execute("SELECT fetched_at, digest, mode FROM source_tables WHERE source = ? AND table_id = ?",
                        table).fetchone()
    if last is None:
        return
    new_time, old_time = datetime.fromisoformat(doc["fetched_at"]), datetime.fromisoformat(last[0])
    if new_time < old_time:
        raise ValueError(f"file is older than the database ({doc['fetched_at']} < {last[0]})")
    if new_time == old_time and get_digest(doc) != last[1]:
        raise Conflict(f"another file with the same time {last[0]} is already in the database")
    # 局部文件如果当成整表再导入，没提到的值会被误标，所以不允许换方式
    if new_time == old_time and mode != last[2]:
        raise Conflict(f"this file was imported as {last[2]} before, not {mode}")


def make_status(doc, data, partial):
    """
    Return a function: what is the status of an old value that has no new number?
    """
    known = known_areas(doc["table"])
    blank = set(data["blank"])
    unusable = {(p["indicator_id"], p["area"], p["period"]) for p in data["problems"] + data["special"]}
    # 看不出是哪个地区的：这个指标这一期的旧值都要核对
    unclear = {(i, period) for i, area, period in blank | unusable if area not in known}
    listed = {x["_id"] for x in doc["indicators"]}

    def status(key, old_status):
        indicator_id, _, period = key
        # 先看来源对这个位置本身说了什么，再看其他情况
        if key in unusable:
            return "pending"
        if key in blank:
            return "expired"        # 来源明确给了空值，整表和局部都一样
        if partial:
            return old_status       # 局部更新：没提到的值不动
        if indicator_id not in listed:
            return "expired"
        # 整表里有说不清地区的内容，可能说的就是它
        if (indicator_id, period) in unclear:
            return "pending"
        # 文件里根本没提到它，没有依据说它失效
        return "expired" if old_status == "expired" else "pending"
    return status


def save_missing(conn, table, doc, partial):
    """
    Remember which parts the source did not return, and why. Return them, or [] for a partial file.
    记下来源没有返回哪些格子、为什么，并返回这份清单。局部文件返回 []。
    """
    if partial:
        # 局部更新：这次返回了哪些就去掉哪些，分几次补齐也可以
        conn.executemany("DELETE FROM missing_parts WHERE source = ? AND table_id = ? "
                         "AND period = ? AND indicator_id = ? AND area = ?",
                         [(*table, *cell) for cell in find_covered(doc["table"], doc["results"])])
        return []
    # 整表：按现在的指标清单重新记录，已退出的指标不再算缺
    cells = find_missing(doc)
    conn.execute("DELETE FROM missing_parts WHERE source = ? AND table_id = ?", table)
    conn.executemany("INSERT INTO missing_parts VALUES (?, ?, ?, ?, ?, ?)", [(*table, *cell) for cell in cells])
    return cells


def check_saved(conn, table, data, fetched_at, partial):
    """
    Read the values back and compare them one by one with the clean data.
    An error here undoes the whole table.
    """
    wanted = {(r["indicator_id"], r["area"], r["period"], r["period_std"], r["frequency"], r["name"],
               r["unit"], r["unit_std"], r["unit_note"], r["value"], fetched_at) for r in data["rows"]}
    saved = set(conn.execute(
        "SELECT indicator_id, area, period, period_std, frequency, name, unit, unit_std, unit_note, value, updated_at "
        "FROM data_values WHERE source = ? AND table_id = ? AND status = 'valid'", table))
    lost = wanted - saved
    # 局部更新时，没提到的旧值仍然有效，不算多出来的
    extra = set() if partial else saved - wanted
    if lost or extra:
        raise ValueError(f"the database does not match the file: {len(lost)} values are missing or different, "
                         f"{len(extra)} values should not be there")


def save_table(conn, doc, partial=False):
    """
    Save one table. All of it is saved, or nothing.
    partial=False: the file has the whole table (what fetcher.py always asks for).
    partial=True:  the file only has some of the values, the others are not touched.
    Return the clean data and warnings about missing parts.
    """
    table = (doc["table"]["code"], doc["table"]["id"])
    fetched_at = doc["fetched_at"]
    mode = "partial" if partial else "full"
    data = clean_table(doc)
    get_status = make_status(doc, data, partial)
    # 局部更新里没写地区的空值：不改任何旧值，只记录下来
    no_area = [key for key in data["blank"] if key[1] is None] if partial else []

    # with conn：全部成功才提交，中途出错就撤回
    with conn:
        check_time(conn, table, doc, mode)
        last = conn.execute("SELECT full_at FROM source_tables WHERE source = ? AND table_id = ?",
                            table).fetchone()
        full_at = fetched_at if not partial else last[0] if last else None
        conn.execute("INSERT OR REPLACE INTO source_tables VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (*table, doc["table"]["path"], fetched_at, get_digest(doc), mode, full_at))

        # 每个值：名称、单位、标准单位、核对原因、数值、状态、更新时间
        old = {tuple(r[:3]): tuple(r[3:]) for r in conn.execute(
            "SELECT indicator_id, area, period, name, unit, unit_std, unit_note, value, status, updated_at "
            "FROM data_values WHERE source = ? AND table_id = ?", table)}
        new = {(r["indicator_id"], r["area"], r["period"]):
               (r["name"], r["unit"], r["unit_std"], r["unit_note"], r["value"], "valid", fetched_at) for r in data["rows"]}
        for key, (*about, status, updated_at) in old.items():
            if key not in new:
                new[key] = (*about, get_status(key, status), updated_at)

        # 指标清单取最新一期的名称和单位，优先用有效的值。先排序，每次结果都一样
        latest = {}
        for (indicator_id, _, period), state in new.items():
            choice = (state[-2] == "valid", period, state[0], state[1])
            latest[indicator_id] = max(choice, latest.get(indicator_id, choice))
        conn.executemany("INSERT OR REPLACE INTO indicators VALUES (?, ?, ?, ?, ?)",
                         [(*table, i, name, unit) for i, (_, _, name, unit) in latest.items()])

        for key, state in new.items():
            # 除了更新时间，任何一项变了，都先把原来的记进历史
            if key in old and old[key][:-1] != state[:-1]:
                conn.execute("INSERT INTO value_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (*table, *key, *old[key], fetched_at))
            conn.execute("INSERT OR REPLACE INTO data_values VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (*table, *key, *parse_period(key[2]), *state))

        # 走到这里，时间相同就一定是同一个文件，重复导入时问题不重复记
        conn.execute("DELETE FROM problems WHERE source = ? AND table_id = ? AND fetched_at = ?",
                     (*table, fetched_at))
        for p in data["problems"] + data["special"]:
            conn.execute("INSERT INTO problems VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (*table, p["indicator_id"], p["area"], p["period"],
                          json.dumps(p["value"], ensure_ascii=False), p["reason"], fetched_at))
        conn.executemany("INSERT INTO problems VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                         [(*table, *key, "empty value without area", fetched_at) for key in no_area])
        cells = save_missing(conn, table, doc, partial)
        check_saved(conn, table, data, fetched_at, partial)
    if partial:
        return data, [f"{code} {i} (empty value without area)" for i, _, code in no_area]
    return data, describe_missing(doc, cells)


def import_table(conn, doc):
    """
    Save one checked file into the database and show what a person should know.
    Return True if it worked. If not, this table in the database is not changed.
    """
    path = doc["table"]["path"]
    try:
        data, missing = save_table(conn, doc)
    except Exception as e:      # 单表出任何错都只影响这张表
        log("Failed:", path, "-", f"{type(e).__name__}: {e}")
        if isinstance(e, Conflict):
            keep_conflict(doc, f"Conflict: {e}")
        return False
    log(f"    Imported and checked, {len(data['rows'])} values")
    bad = len(data["problems"]) + len(data["special"])
    if bad:
        log(f"{bad} values cannot be used, see the problems table:", path)
    for text in units_to_check(data):
        log("Check the unit:", text)
    if missing:
        log(f"{len(missing)} missing parts ({', '.join(missing[:5])}):", path)
    # 每种没有返回的格子各有几个，说法和完整性检查一样 / how many cells of each kind were not returned, in the words of completeness.py
    for reason, number in conn.execute("SELECT reason, COUNT(*) FROM missing_parts WHERE source = ? AND table_id = ? GROUP BY reason",
                                       (doc["table"]["code"], doc["table"]["id"])):
        log(f"    {number} cells were not returned: {reason}")
    return True


def is_imported(conn, doc):
    """
    Is the content of this file already in the database? Not if an older program wrote no reasons for its missing cells.
    这个文件的内容是不是已经在数据库里？旧程序没写缺失原因的，要再导入一次。
    """
    if conn.execute("SELECT 1 FROM missing_parts WHERE source = ? AND table_id = ? AND reason IS NULL",
                    (doc["table"]["code"], doc["table"]["id"])).fetchone():
        return False
    row = conn.execute("SELECT fetched_at, digest, mode FROM source_tables WHERE source = ? AND table_id = ?",
                       (doc["table"]["code"], doc["table"]["id"])).fetchone()
    return row == (doc["fetched_at"], get_digest(doc), "full")


def save_tables(conn, tables):
    """
    Import all saved files again, no request is sent.
    One bad table does not stop the others. Return how many tables failed.
    """
    fails = 0
    for table in tables:
        doc, problem = load_checked(table)
        if problem == "not saved":
            continue
        if problem:
            fails += 1
            print("Failed:", table["path"], "-", problem)
            continue
        print(table["path"])
        if not import_table(conn, doc):
            fails += 1
    return fails


if __name__ == "__main__":
    conn = sqlite3.connect(DB_FILE)
    try:
        create_tables(conn)
    except (WrongDatabase, sqlite3.DatabaseError) as e:
        conn.close()
        raise SystemExit(f"Stopped: {e}")
    fails = save_tables(conn, saved_tables())
    print("indicators: ", conn.execute("SELECT COUNT(*) FROM indicators").fetchone()[0])
    for status, count in conn.execute("SELECT status, COUNT(*) FROM data_values GROUP BY status"):
        print(f"data_values: {count} {status}")
    conn.close()
    sys.exit(1 if fails else 0)

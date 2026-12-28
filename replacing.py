"""
Which version is in use, and may a new version replace it? Both are decided only here, for every way of fetching.
1. Nothing was ever saved: the first version is used.
2. The version in use cannot be read: nothing can be compared, so nothing replaces it. The user has to look at it.
3. The new version has less, or it was refused before: only the user can accept it, after seeing the list.
Nothing here asks the website, and the files of an old version are never changed.
哪个版本正在用，新版本能不能换上去，都只在这里判断，所有抓取方式都走这里。
1. 从来没有保存过：第一个版本直接用。
2. 正在用的版本读不出：没法比较，什么都不换，要用户去检查。
3. 新版本内容变少，或者以前被拒绝过：只有用户看过清单、明确接受才换上。
这里都不联网，也从不改动旧版本的文件。
"""
import hashlib
import json
import shutil
from collections import Counter
from datetime import datetime

import storage
from client import RequestFailed
from completeness import NOT_KNOWN, check_version, not_known_text, unreadable_dates
from config import DATABASES, NATION, PROVINCES
from fetcher import check_table, get_area, is_blank, is_lost, known_areas, read_indicators
from index import index_version
from lock import only_one

LISTED = 10         # 原因里最多列出几个格子 / how many cells are listed in a reason
AREAS = {x["value"]: x["text"] for x in NATION + PROVINCES}


class NotReplaced(RequestFailed):
    """
    The new version has less than the one in use, or the one in use cannot be read. The table failed, the network did not.
    A refused version stays in its folder in data/archive.
    新版本的内容比正在用的少，或者正在用的版本读不出。这张表算失败，但不是网络问题。被拒绝的版本留在 data/archive 自己的文件夹里。
    """


class CannotAccept(ValueError):
    """
    This version cannot be accepted. code: CHANGED, NOT_ACCEPTABLE
    不能接受这个版本。CHANGED 是和用户看到的清单不同了，NOT_ACCEPTABLE 是版本本身有问题。
    """
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# ---- 正在用的版本 / the version in use ----

def load_in_use(table):
    """
    The content of the version in use and the problem. Both are None if nothing was ever saved.
    It is always the newest finished version, or the old file. If it is damaged, no older one takes its place here,
    because the newest one can have periods that the older ones do not have.
    正在用的版本的内容，以及它的问题。从来没有保存过时两个都是 None。
    正在用的总是最新抓完的版本，没有版本时是旧文件。它坏了也不拿更早的版本代替，因为它可能多出几期。
    """
    name = None
    try:
        names = storage.known_names(table)
        if not names:
            return None, None
        name = names[0]
        doc = storage.load_saved(table, name, copy=True)
        if name == "old":       # 旧文件没有校验码，只能检查内容 / the old file has no digest, only its content can be checked
            storage.check_doc(table, doc)
        return doc, None
    except Exception as e:      # 坏文件什么错都可能出 / a bad file can give any error
        if name and storage.is_unclear(table, name):        # 不能说它“正在用”，只是分不清 / do not say that it is in use, nobody knows
            return None, f"Nobody knows whether the version {name} was ever finished: version.json.gz is missing and there is no record of it. " \
                         "It may be the one in use, so a new version cannot be compared with it. " \
                         f"See the README for what to do with: {', '.join(storage.unclear_folders(table))}"
        name = f"version {name} in use" if name else "list of versions"
        return None, f"The {name} cannot be read, so a new version cannot be compared with it. Please check the files: {type(e).__name__}: {e}"


def can_restore(table, before):
    """
    Is only version.json.gz of the version in use damaged? Also the rules for a good table must be kept.
    正在用的版本是不是只坏了 version.json.gz？内容还要符合现在的规则。
    """
    try:
        return bool(before and before.get("restored")) and storage.check_doc(table, before) is None
    except Exception:       # 坏内容什么错都可能出 / bad content can give any error
        return False


def restore(table, before):
    """
    Only version.json.gz of the version in use is damaged, and its responses are proved to be the same, see storage.load_saved().
    Copy them into a new version, byte by byte. Nothing is asked, the old folder stays as it is.
    正在用的版本只是 version.json.gz 坏了，响应已经证明没有变，见 storage.load_saved()。
    把响应逐字节复制成一个新版本，不请求网站，旧文件夹不动。
    """
    old, folder = storage.table_folder(table) / before["version"], storage.new_version(table)
    storage.write_decision(folder, storage.STARTED)
    for number in range(len(before["results"]) + 1):
        shutil.copyfile(storage.batch_file(old, number), storage.batch_file(folder, number))
    take_into_use(table, folder, len(before["results"]) + 1)


def take_into_use(table, folder, count, accepted=None):
    """
    The only way for a version to become the one in use. Raise NotReplaced if it must not. count: how many responses it has.
    accepted: the stamp of the list that the user has seen and accepted, see accept().
    一个版本要换上去，只能走这里。不能换时抛出 NotReplaced。count 是响应的个数。accepted 是用户看过并接受的清单的校验码，见 accept()。
    """
    reason = None if accepted else why_not(table, folder)
    if reason:
        # 先存盘再报告，以后不管怎么重启、续传，都不会再用它 / saved first: after any restart it is still refused
        storage.write_decision(folder, storage.REFUSED, reason=reason)
        raise NotReplaced(f"The new version {folder.name} is not used, the old one is kept: {reason}")
    if accepted:
        storage.write_decision(folder, storage.ACCEPTED, stamp=accepted)
    storage.finish_version(table, folder, count)
    storage.write_decision(folder, storage.USED)
    storage.remember_versions(table)
    index_version(folder)


# ---- 比较 / comparing ----

def read_cells(results, limit=None):
    """
    What is in these responses? Return the cells as {(indicator, area, period): value}, how many values every
    (indicator, period) has, also without an area, and all periods.
    Older programs saved some cells twice. They count once, the number is kept, and there are never more than limit areas.
    这些响应里有什么？返回格子 {(指标, 地区, 期间): 原值}、每个（指标，期间）共有几个值（没写地区的也算）和全部期间。
    旧程序存过重复的格子：只算一个，留下有数值的，个数也不会超过地区数 limit。
    """
    cells, counts, periods = {}, Counter(), set()
    for batch in results:
        for p in batch:
            periods.add(p["code"])
            for v in p["values"]:
                area = get_area(v)
                key = (v["_id"], area, p["code"])
                counts[v["_id"], p["code"]] += area is None or key not in cells
                if area is not None and (key not in cells or is_blank(cells[key])):
                    cells[key] = v["value"]
    return cells, Counter({key: min(n, limit or n) for key, n in counts.items()}), periods


def find_lost(before, results, limit=None):
    """
    What does the content in use have that the new responses do not have? A number that became another number is not lost.
    gone: the cell is not there any more. emptied: it is there, but its value became empty or text. periods: whole periods.
    One cell is (indicator, area, period, old value, new value). The area is None if the website never wrote it.
    正在用的内容里有、新的响应里没有的东西。数值改成另一个数值不算。
    gone 是格子不见了，emptied 是格子还在、数值变成了空值或文字，periods 是整期不见。
    一个格子写成（指标，地区，期间，原值，新值）。网站没写过地区的，地区是 None。
    """
    (old, old_counts, old_periods), (new, new_counts, new_periods) = read_cells(before["results"], limit), read_cells(results, limit)
    gone = [(*key, value, None) for key, value in old.items() if key not in new and not is_blank(value)]
    emptied = [(*key, value, new[key]) for key, value in old.items() if key in new and is_lost(value, new[key])]
    # 空值有时写地区、有时不写，所以按个数比：同一个指标同一期少了几个，就是不见了几个
    # the website sometimes writes no area for empty values, so count them: how many fewer are there for this indicator and period?
    fewer = old_counts - new_counts
    for i, _, period, *_ in gone:
        fewer[i, period] -= 1
    blanks = {}
    for (i, area, period), value in old.items():
        if (i, area, period) not in new and is_blank(value):
            blanks.setdefault((i, period), []).append((i, area, period, value, None))
    for (i, period), number in fewer.items():
        if number > 0:
            found = blanks.get((i, period), [])[:number]
            gone += found + [(i, None, period, "", None)] * (number - len(found))
    order = {x["_id"]: n for n, x in enumerate(before["indicators"])}

    def place(cell):
        return cell[2], order[cell[0]], cell[1] or ""
    return {"gone": sorted(gone, key=place), "emptied": sorted(emptied, key=place), "periods": sorted(old_periods - new_periods)}


def compare(table, folder, before):
    """
    Compare a new version with the one in use, complete or not. before: its content, from load_in_use().
    The new version is not finished yet, but every response is here. Return None if there is nothing to compare.
    unknown: cells that the new version cannot explain, although the one in use explains every cell.
    把新版本和正在用的版本比较，不管它完不完整。before 是它的内容，来自 load_in_use()。
    这时新版本的响应都收齐了，但还没有定为完成。没有可比的就返回 None。
    unknown 是正在用的版本每一格都有交代、新版本却说不清的格子。
    """
    if before is None:
        return None
    report = check_version(table, folder)
    if any(b["state"] != "good" for b in report["batches"]):
        return None         # 还没收齐，或者有坏的，由别的检查处理 / not all are here, or one is bad: other checks handle that
    _, data = storage.read_batches(folder, len(report["batches"]))
    found = {**find_lost(before, data[1:], len(known_areas(table))), "before": before, "after": data, "report": report, "folder": folder, "unknown": []}
    found["not_known"] = report["cells"].get(NOT_KNOWN, 0)
    # 不见的格子本来就说不清，已经列出时不重复列 / cells that are gone are not known either, do not list them twice
    if found["not_known"] and not found["gone"] and before.get("version"):
        place = storage.table_folder(table) / before["version"]
        old = check_version(before["table"], place)
        if all(b["state"] == "good" for b in old["batches"]) and not old["cells"].get(NOT_KNOWN):
            found["unknown"] = report["unknown"]
    return found


def has_less(found):
    return bool(found and (found["gone"] or found["emptied"] or found["periods"] or found["unknown"]))


def names_of(found):
    """
    The names of the indicators, from the version in use
    指标的名称，来自正在用的版本。
    """
    return {x["_id"]: (x.get("i_showname") or x["_id"]).strip() for x in found["before"]["indicators"]}


def why_not(table, folder):
    """
    May this new version replace the one in use? Return None if it may, or the reason
    新版本能不能换上去？可以就返回 None，不能就返回原因。
    """
    before, problem = load_in_use(table)
    if problem:
        return problem
    found = compare(table, folder, before)
    if not has_less(found):
        # 以前被拒绝过的，就算现在比不出少了什么，也不能自动换上 / once refused, it is never used without the user
        return None if storage.read_decisions(folder)[-1]["decision"] == storage.STARTED else "it was refused before, the table must be fetched again"
    gone, emptied, periods = found["gone"], found["emptied"], found["periods"]
    if not gone and not emptied and not periods:
        dates = unreadable_dates(read_indicators(found["after"][0]))     # 可能是因为日期读不懂，要写明 / maybe a date cannot be read, then name it
        return not_known_text(found["not_known"]) + (f": {dates[0]}" if dates else "") + (f" and {len(dates) - 1} more" if len(dates) > 1 else "")
    parts = [f"{len(gone)} old cells are missing"] if gone else []
    if periods:
        parts.append(f"{len(periods)} whole periods are gone ({periods[0]} to {periods[-1]})")
    if emptied:
        parts.append(f"{len(emptied)} values are empty or text now")
    names, cells = names_of(found), gone + emptied
    listed = ", ".join(f"{names[i]} {AREAS.get(area) or area or '-'} {period}" for i, area, period, *_ in cells[:LISTED])
    return ", ".join(parts) + (f": {listed}" if listed else "") + (f" and {len(cells) - LISTED} more" if len(cells) > LISTED else "")


# ---- 用户接受 / the user accepts ----

def find_refused(table):
    """
    The newest version of this table that was not used because it has less, or None. Only versions newer than the one in use count.
    这张表最新的、因为内容变少没有换上的版本，没有就返回 None。只看比正在用的更新的版本。
    """
    before, _ = load_in_use(table)
    if before is None:      # 没有旧版本，或读不出：列不出少了什么，就不能接受 / without the list of what is missing nothing can be accepted
        return None
    for folder in storage.all_versions(table):
        if storage.was_finished(folder):
            return None
        found = compare(table, folder, before)
        if has_less(found):
            return {**found, "table": table, "stamp": make_stamp(table, found), "problem": why_not_accept(table, found)}
    return None


def version_name(doc):
    return doc.get("version") or "old"


def make_stamp(table, found):
    """
    A digest of both versions, every byte, and of the list. The user accepts exactly this.
    两个版本的每个字节和清单合起来的校验码。用户接受的就是它，任何一处变了，校验码就不同。
    """
    before = found["before"]
    old = sorted((storage.table_folder(table) / before["version"]).glob("*.json.gz")) if before.get("version") else [storage.table_file(table)]
    files = [[p.name, storage.file_digest(p)] for p in [*old, *sorted(found["folder"].glob("*.json.gz"))] if p.name != storage.DECISION_FILE]
    content = [version_name(before), found["folder"].name, files, *(found[k] for k in ("gone", "emptied", "periods", "unknown"))]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode()).hexdigest()


def why_not_accept(table, found):
    """
    Some versions cannot be accepted at all: a wrong format, damaged or extra files, a list of indicators that may be cut off.
    Return the reason or None. Cells that are there twice make a response bad, so compare() never gets that far.
    有的版本不能接受：格式不对、文件损坏或多余、指标清单可能没抓全。返回原因，可以接受就返回 None。
    有重复格子的响应本身就不合格，到不了这一步。
    """
    if "total" not in found["after"][0]:
        return "the website did not say how many indicators there are"
    extra = next((r for r in found["report"]["reasons"] if r.startswith("files that are not needed")), None)
    if extra:
        return extra
    try:
        records, data = storage.read_batches(found["folder"], len(found["report"]["batches"]))
        storage.check_requests(table, read_indicators(data[0]), records)
        check_table(table, read_indicators(data[0]), data[1:], int(records[-1]["fetched_at"][:4]))
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    return None


def record_file(table, version):
    return storage.DATA / "accepted" / DATABASES[table["code"]][0] / f"{table['id']}_{version}.json.gz"


def accept(table, old, new, stamp):
    """
    The user has seen the list and accepts that this version has less. Everything is checked again: if any of the two versions
    is not the same as in the list, nothing happens. The old version is not changed. The new one is used from now on,
    and later versions are compared with it. Its completeness is still decided by the usual rules.
    用户看过清单，接受这个内容变少的版本。这里全部重新核对，两个版本有一个和清单上的不同，就什么都不做。
    旧版本不动。以后用新版本，后面的更新也和它比较。完整不完整仍按原来的规则判断。
    """
    with only_one():        # 采集正在运行时不能换 / not while a task is running
        _, unreadable = load_in_use(table)
        if unreadable:
            raise CannotAccept("NOT_ACCEPTABLE", unreadable)
        found = find_refused(table)
        if found is None or (version_name(found["before"]), found["folder"].name, found["stamp"]) != (old, new, stamp):
            raise CannotAccept("CHANGED", "One of the two versions is not the same any more, please look at the list again")
        if found["problem"]:
            raise CannotAccept("NOT_ACCEPTABLE", found["problem"])
        # 先写记录再换：中途退出时只多一份没有生效的记录，不会有“换了却没有记录” / the record first: a version is never used without its record
        path = record_file(table, new)
        record = {"format": 1, "accepted_at": datetime.now().isoformat(timespec="microseconds"), "table": table, "old_version": old, "new_version": new,
                  "stamp": stamp, "finished": False, "names": names_of(found), **{k: found[k] for k in ("gone", "emptied", "periods", "unknown", "not_known")}}
        storage.write_file(path, record)
        try:
            take_into_use(table, found["folder"], len(found["report"]["batches"]), accepted=stamp)
        except BaseException:
            if not storage.was_finished(found["folder"]):
                path.unlink(missing_ok=True)
            raise
        record["finished"] = True
        storage.write_file(path, record)
    return record


def read_accepted(table, version):
    """
    What the user accepted when this version was taken into use, or None. A damaged record accepts nothing.
    If the program died before the version was really used, the record stays "finished": False and the folder is not finished:
    it accepts nothing, and the user is asked again.
    换上这个版本时用户接受了什么，没有就返回 None。记录坏了就当作没有接受过。
    程序在写了记录、还没换上时退出，记录里的 finished 还是 False，文件夹也没有完成，这样不算接受过，会重新问用户。
    """
    folder = storage.table_folder(table) / version
    try:
        record = storage.read_file(record_file(table, version))
        # 真正换上了才算：文件夹里要有同一次接受的决定，而且已经抓完 / it counts only if this very list was accepted for the folder, and the version was finished
        stamps = [x.get("stamp") for x in storage.read_decisions(folder) if x["decision"] == storage.ACCEPTED]
        if record["stamp"] not in stamps or not storage.was_finished(folder):
            return None
        good = record["format"] == 1 and record["new_version"] == version and (record["table"]["code"], record["table"]["id"]) == (table["code"], table["id"])
        return record if good and all(isinstance(record[k], list) for k in ("gone", "emptied", "periods", "unknown")) else None
    except FileNotFoundError:
        return None
    except Exception as e:      # 坏文件什么错都可能出 / a bad file can give any error
        print(f"Cannot read {record_file(table, version)}: {type(e).__name__}: {e}")
        return None

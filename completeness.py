"""
Is a saved table really complete? Nothing is fetched or changed, only the saved files are read.
python completeness.py                  every saved table, one line each
python completeness.py DATABASE:TABLE   one table: every version, every response file and what is not known

complete      every needed response is there and good, and every cell is explained
incomplete    a response is missing, damaged, empty or wrong
unknown       the responses are good, but something cannot be proved from them. This is never counted as complete

检查保存的表是不是真的完整，只读文件，不联网，不改动。
complete（完整）：该有的响应都在、都合格，每个格子都有交代。
incomplete（不完整）：有响应缺少、损坏、为空或者不对。
unknown（无法确认）：响应都合格，但有些地方只凭文件证明不了。不算完整。
"""
import json
import sys
from collections import Counter
from datetime import datetime

import storage
from catalog import saved_tables
from client import read_response
from config import DATABASES
from fetcher import (OLD_FIRST_YEAR, all_periods, check_batch, first_period, get_area, is_blank, is_special, known_areas,
                     read_indicators, split_indicators)

COMPLETE, INCOMPLETE, UNKNOWN = "complete", "incomplete", "unknown"

# 每个格子（指标 + 地区 + 期间）属于哪一种 / what is known about each cell (indicator + area + period)
VALUE = "value"                     # 有内容 / has content
BLANK = "blank at the source"       # 网站明确给了空值或 -- / the website returned an empty value or a sign like --
OUTSIDE = "outside the declared range"      # 指标还没开始或已停更，网站自己写明了起止时间 / before the start or after the end that the website wrote
NOT_DUE = "not due yet"             # 抓取时这一期还没结束 / the period was not over when it was fetched
NOT_FETCHED = "not fetched"         # 所在的响应缺少或不能用 / its response is missing or bad
NOT_ASKED = "not asked for"         # 旧程序没有请求过 1948 年 / an older program did not ask for 1948
NOT_OFFERED = "not offered by the website"  # 早期网站没提供：比网站能查到的第一期还早 / before the first period that the website has at all
NOT_KNOWN = "missing, the cause is not known"       # 应有但缺失，原因无法确认 / it should be there, nobody knows why it is not
# 入库记录 missing_parts 和验收报告用的也是这些说法 / missing_parts in the database and the acceptance report use the same words

# 应该有、现在却没有的格子 / cells that should be there
EXPECTED = (NOT_KNOWN, NOT_FETCHED, NOT_ASKED)

# NOT_KNOWN 的几种情况 / the cases of NOT_KNOWN
TWICE = "more than once in the response"
NO_AREA = "empty, but the area is not written"
LAST_YEAR = "not in the response, the website only wrote the year in which the indicator ends"
LOST = "not in the response"

# 网站能查到的第一期。2026-12-28 核实，证据在 data/evidence/early_periods。
# 季度和月度：网页的程序里写着这两个期间，单独请求也没有更早的。
# 年度：从 1900 年开始请求 4 张样本表（030 到 033），网站从 1948 年列起，那一年全是空值。其他年度表没有查过
# The first period that the website has. Checked on 2026-12-28.
# Quarters and months: the program of its web page has these two periods, and requests for earlier ones gave nothing.
# Years: 4 sample tables were asked for from 1900 on (030 to 033), the answers begin at 1948, which is empty.
# Other yearly tables were not checked
FIRST_OFFERED = {"3": "1948YY", "6": "1948YY", "2": "198601SS", "5": "198601SS", "1": "198301MM", "4": "198301MM"}

# 上面和下面的规则改了就加 1，索引里按旧规则得出的结论会重做
# add 1 when the rules in this file change, then the index with the old results is made again
RULES = 5


def period_of(code, date):
    """
    The period code of one day in this database, for example 202511MM
    某一天在这个库里属于哪一期，例如 202511MM。
    """
    number = {"YY": "", "SS": f"{(date.month - 1) // 3 + 1:02}", "MM": f"{date.month:02}"}
    end = all_periods(code, OLD_FIRST_YEAR)[0][-2:]
    return f"{date.year}{number[end]}{end}"


def read_date(indicator, field):
    """
    The date in this field, None if the website wrote nothing or something that is not a date, see unreadable_dates().
    A year before 1900 is not a real date here: many programs write 0001-01-01 when they have none.
    这一项里的日期。网站没写，或者写的不是日期，都返回 None，后一种由 unreadable_dates() 写明。
    1900 年以前的不当作真的日期：很多程序没有日期时会写 0001-01-01。
    """
    try:
        date = datetime.fromisoformat(indicator.get(field))
    except (TypeError, ValueError, OverflowError):      # 不是文字，或者读不懂 / not a text, or not a date
        return None
    return date if date.year >= 1900 else None


def unreadable_dates(indicators):
    """
    One text for every start or end that the website wrote, but that cannot be read as a date. It names the indicator and what was written.
    Such a date proves nothing, so the table is not known to be complete. Other tables go on.
    网站写了、却读不懂的开始或结束日期，每个写成一句，写明指标和原文。
    这样的日期什么也证明不了，所以这张表无法确认，但不影响其他表。
    """
    return [f"the {name} date of indicator {' '.join(str(x.get('i_showname') or '-').split())} ({x['_id']}) cannot be read: "
            f"{json.dumps(x[field], ensure_ascii=False)}"
            for x in indicators for name, field in (("start", "daterange_sdate"), ("end", "daterange_edate"))
            if x.get(field) not in (None, "") and read_date(x, field) is None]


def declared(code, indicator, field):
    """
    The first or last period that the website wrote for this indicator, None if it wrote nothing that can be read
    网站给这个指标写的开始或结束期间，没写或读不懂就是 None。
    """
    date = read_date(indicator, field)
    return period_of(code, date) if date else None


def end_of_year(code, indicator):
    """
    The last period of the year in which the indicator ends, None if the website wrote no end that can be read.
    The website only means the year: in all 19 indicators with an end (saved on 2026-12-28) it wrote January 1, but the values go
    on to December or to the fourth quarter of that year. So a period in this year is never proved to be after the end.
    指标结束那一年的最后一期，网站没写结束时间或写的读不懂就是 None。
    网站写的只是年份：2026-12-28 保存的 19 个有结束时间的指标，写的都是 1 月 1 日，数值却一直到当年 12 月或第 4 季度。
    所以这一年里的期间都不能证明是“结束以后”。
    """
    date = read_date(indicator, "daterange_edate")
    return period_of(code, datetime(date.year, 12, 31)) if date else None


def explain_cells(table, group, batch, fetched_at, late=False):
    """
    Explain every cell of one good response, one after another: (indicator id, period, area, kind, reason).
    The reason is only given for NOT_KNOWN. late: the request began at 1949, so nobody asked for 1948.
    The check for complete tables and the import into the database both ask here, so they always say the same about a cell.
    给一个合格响应里的每个格子找到交代，逐个返回（指标编号，期间，地区，种类，原因），只有 NOT_KNOWN 才有原因。
    late 表示请求从 1949 年开始，没有问过 1948 年。完整性检查和入库都用这一个判断，对同一格的说法总是一样。
    """
    code = table["code"]
    areas = known_areas(table)
    now = period_of(code, datetime.fromisoformat(fetched_at))
    texts, no_area, twice = {}, set(), set()
    repeated = {p for p, n in Counter(p["code"] for p in batch).items() if n > 1}   # 同一期返回了几次 / periods returned more than once
    for p in batch:
        for v in p["values"]:
            key = (v["_id"], p["code"], get_area(v))
            if key[2] not in areas:
                no_area.add(key[:2])
            elif key in texts:
                twice.add(key)      # 同一格出现了几次 / the same cell more than once
            texts[key] = v["value"]

    periods = [p for p in all_periods(code, int(fetched_at[:4])) if p <= now]
    periods = sorted({*periods, *(p["code"] for p in batch)})
    for x in group:
        start, end, last = declared(code, x, "daterange_sdate"), declared(code, x, "daterange_edate"), end_of_year(code, x)
        wrong = unreadable_dates([x])       # 日期读不懂时，缺的格子写明是哪个日期 / a lost cell names the date that cannot be read
        # 只有网站写明的开始和结束才算依据，不能因为后面几期是空的就猜更早的也没有
        # only a start and end written by the website count. Empty periods say nothing about the periods before them
        for p in periods:
            for area in areas:
                key = (x["_id"], p, area)
                kind, reason = NOT_KNOWN, ""
                if key in twice or p in repeated:
                    reason = TWICE
                elif key in texts:
                    kind = BLANK if is_blank(texts[key]) or is_special(texts[key]) else VALUE
                elif (start and p < start) or (last and p > last):
                    kind = OUTSIDE
                elif late and p < str(OLD_FIRST_YEAR):
                    kind = NOT_ASKED
                elif p >= now:
                    kind = NOT_DUE
                elif (x["_id"], p) in no_area:
                    reason = NO_AREA
                else:
                    reason = LAST_YEAR if end and p > end else wrong[0] if wrong else LOST
                yield x["_id"], p, area, kind, reason


def check_cells(table, group, batch, fetched_at, late=False):
    """
    Count the cells of one good response, see explain_cells().
    Return how many cells of each kind, and the list of (indicator name, period, how many areas, reason) not known.
    数一数一个合格响应里的格子，规则见 explain_cells()。返回每种格子的数量，以及无法确认的清单。
    """
    names = {x["_id"]: (x.get("i_showname") or x["_id"]).strip() for x in group}
    counts, unknown = Counter(), Counter()
    for indicator, period, _, kind, reason in explain_cells(table, group, batch, fetched_at, late):
        counts[kind] += 1
        if kind == NOT_KNOWN:
            unknown[indicator, period, reason] += 1
    return counts, [(names[indicator], period, number, reason) for (indicator, period, reason), number in unknown.items()]


def begins_at_first(table, batches):
    """
    Does every indicator begin exactly at the known first period of the website, and is nothing earlier in any response?
    batches: the content of every response with values.
    是不是全部指标都正好从已核实的网站第一期开始，也没有任何响应提到更早的期间？batches 是每个数值响应的内容。
    """
    first = FIRST_OFFERED.get(table["code"])
    starts = {}
    for batch in batches:
        for p in batch:
            for v in p["values"]:
                starts[v["_id"]] = min(starts.get(v["_id"], p["code"]), p["code"])
    return first is not None and set(starts.values()) == {first} and all(p["code"] >= first for batch in batches for p in batch)


def find_missing(doc):
    """
    The cells of a saved table that the website did not return, for missing_parts in the database: [(period, indicator id, area, kind)].
    Every cell that should be there is listed. Cells with an explanation (OUTSIDE, NOT_DUE) are listed after the first value of
    their response. Before it the table has not started, these cells and NOT_OFFERED are only counted in the reports.
    一张已保存的表里网站没有返回的格子，给数据库的 missing_parts 用：[(期间, 指标编号, 地区, 种类)]。
    应有的格子全部列出。有解释的（OUTSIDE、NOT_DUE）从所在响应的第一个数值开始列。
    在那之前表还没有开始，这些格子和 NOT_OFFERED 只在报告里计数。
    """
    table, late, found = doc["table"], doc.get("late", False), []
    groups = split_indicators(table, doc["indicators"])
    early = FIRST_OFFERED[table["code"]] if not late and begins_at_first(table, doc["results"]) else ""
    # 每个响应各有抓取时间，旧文件只有一个 / every response has its own time, an old file has only one
    for group, batch, time in zip(groups, doc["results"], doc.get("times") or [doc["fetched_at"]] * len(groups)):
        first = first_period(batch)
        for indicator, period, area, kind, reason in explain_cells(table, group, batch, time, late):
            if kind in EXPECTED and reason != TWICE and period >= early or kind in (OUTSIDE, NOT_DUE) and first and period >= first:
                found.append((period, indicator, area, kind))
    return found


def describe_missing(doc, cells):
    """
    The cells of find_missing() that should be there, as short texts for people
    find_missing() 找到的格子里应有却没有的，写成给人看的短句。
    """
    number = Counter((period, indicator) for period, indicator, _, kind in cells if kind in EXPECTED)
    areas = len(known_areas(doc["table"]))
    return [f"{period} {indicator} ({areas - n} of {areas} areas)" for (period, indicator), n in sorted(number.items())]


def explain_early(table, batches, unknown, counts):
    """
    Cells before the first period of the website are "not offered", but only if all of this is true:
    every response is good, so each request asked for all periods; every indicator starts at the same period;
    nothing earlier is in any response; and this period is the known first period of the website.
    Then a response that was cut off cannot look like a table that starts later. Cells lost after this period stay not known.
    batches: the content of every response with values. Return the unknown cells that are left.

    比网站第一期还早的格子算“网站没有提供”，但要同时满足：每个响应都合格（所以请求问的是全部期间）；
    全部指标从同一期开始；没有任何响应提到更早的期间；这一期正好是已核实的网站第一期。
    这样，被截断的响应不会被当成开始得晚。这一期之后缺的仍是无法确认。返回剩下的无法确认清单。
    """
    if not begins_at_first(table, batches):
        return unknown
    first = FIRST_OFFERED[table["code"]]
    early = [x for x in unknown if x[1] < first]
    number = sum(x[2] for x in early)
    if number:
        counts[NOT_KNOWN] -= number
        counts[NOT_OFFERED] += number
    return [x for x in unknown if x[1] >= first]


def first_value(batches):
    """
    The first period with content, None if everything is empty
    第一个有内容的期间，全是空的就返回 None。它和网站列出的第一期可以不同。
    """
    return min((p["code"] for batch in batches for p in batch
                if any(not is_blank(v["value"]) and not is_special(v["value"]) for v in p["values"])), default=None)


def check_file(table, group, folder, number, digest):
    """
    Check one response file. group: the indicators it should have, None for file 0.
    digest: from version.json.gz, None if the version is not finished. 校验码，没抓完的版本还没有，写 None。
    Return (state, reason, data, time). The state is good, missing, damaged, empty, wrong,
    or late: good, but an older program did not ask for 1948.
    检查一个响应文件。group 是它应该包含的指标，0 号文件是指标清单，写 None。
    late 表示响应是好的，但旧程序没有请求过 1948 年。
    """
    path = storage.batch_file(folder, number)
    if not path.exists():
        return "missing", "the file is not there", None, None
    try:
        if digest is not None and storage.file_digest(path) != digest:
            return "damaged", "the file was changed after it was saved", None, None
        record = storage.read_file(path)
        data = read_response(record["response"])
        storage.check_time(record["fetched_at"])
    except Exception as e:      # 坏文件什么错都可能出 / a bad file can give any error
        return "damaged", f"{type(e).__name__}: {e}", None, None
    if data in ([], {}) or (group is None and isinstance(data, dict) and not data.get("list")):
        return "empty", "the response has no content", None, record["fetched_at"]
    try:
        storage.check_request(table, group, number, record)
        if group is None:
            read_indicators(data)
        else:
            check_batch(table, group, data, int(record["fetched_at"][:4]))
    except Exception as e:
        return "wrong", f"{type(e).__name__}: {e}", None, record["fetched_at"]
    if storage.asked_late(table, record):
        return "late", storage.LATE, data, record["fetched_at"]
    return "good", "", data, record["fetched_at"]


def not_known_text(number):
    return f"{number} cells are {NOT_KNOWN}"


def make_report(table, version, finished, fetched_at, batches, counts, unknown, problems, doubts=(), value_from=None):
    """
    Put everything together and decide the status
    汇总并得出结论。
    """
    reasons = problems + [f"response {b['number']:03} is {b['state']}: {b['reason']}" for b in batches if b["state"] not in ("good", "late")]
    status = INCOMPLETE if reasons else COMPLETE
    if doubts:
        reasons = reasons + list(doubts)
        status = UNKNOWN if status == COMPLETE else status
    if counts[NOT_KNOWN]:
        reasons = reasons + [not_known_text(counts[NOT_KNOWN])]
        status = UNKNOWN if status == COMPLETE else status
    if counts[NOT_OFFERED]:     # 只是说明，不影响结论 / only an explanation, it does not change the status
        reasons = reasons + [f"{counts[NOT_OFFERED]} cells before {FIRST_OFFERED[table['code']]} are not offered by the website, "
                             f"the first period with a value is {value_from or 'not there'}"]
    if counts[OUTSIDE]:         # 也只是说明 / also only an explanation
        reasons = reasons + [f"{counts[OUTSIDE]} cells are {OUTSIDE}, the website wrote that the indicator begins later or has ended"]
    return {"table": table, "version": version, "finished": finished, "status": status, "reasons": reasons, "fetched_at": fetched_at,
            "batches": batches, "cells": {kind: n for kind, n in counts.items() if n}, "unknown": unknown}


def check_version(table, folder):
    """
    Check one version, finished or not. The list of needed responses is made from the saved indicators.
    检查一个版本，没抓完的也可以。应有哪些响应，由保存的指标清单算出来。
    """
    problems, doubts, digests, last = [], [], {}, None
    try:
        last = storage.read_file(folder / storage.LAST_FILE)
        storage.check_last_file(folder, last)
        digests = {x["name"]: x["sha256"] for x in last["files"]}
        # 网站以后可能会改 root_id。和现在的目录不一样时，不能证明当时问对了
        # the website can change root_id. If it is not the same as in the catalog now, nobody can prove that it was right
        if last["table"]["root_id"] != table["root_id"]:
            doubts.append("root_id is not the same as in the catalog")
        table = last["table"]
    except FileNotFoundError:
        problems.append(f"{storage.LAST_FILE} is missing" if storage.was_finished(folder) else "the version is not finished")
    except Exception as e:
        problems.append(f"{storage.LAST_FILE} is damaged: {type(e).__name__}: {e}")
        last = None

    counts, unknown, batches, groups, contents = Counter(), [], [], [None], []
    number = 0
    while number < len(groups):
        group = groups[number]
        name = storage.batch_file(folder, number).name
        # 抓完的版本里，没有列出的文件用空校验码，一定对不上 / in a finished version a file that is not listed gets an empty digest, so it never fits
        digest = digests.get(name, "") if last else None
        state, reason, data, fetched_at = check_file(table, group, folder, number, digest)
        batches.append({"number": number, "state": state, "reason": reason, "fetched_at": fetched_at,
                        "indicators": [x["_id"] for x in group or []]})
        if number == 0 and data and "total" not in data:     # 不能证明清单没有被截断 / nobody can prove that the list was not cut off
            doubts.append("the website did not say how many indicators there are")
        if number == 0 and data:
            doubts += unreadable_dates(read_indicators(data))
            groups += split_indicators(table, read_indicators(data))
        elif number == 0:
            problems.append("without the list of indicators, the other responses cannot be checked")
        elif data:
            contents.append(data)
            found, lost = check_cells(table, group, data, fetched_at, state == "late")
            counts += found
            unknown += lost
        else:
            periods = all_periods(table["code"], int(folder.name[:4]))
            counts[NOT_FETCHED] += len(group) * len(known_areas(table)) * len(periods)
        number += 1
    if any(b["state"] == "late" for b in batches):      # 每个响应都一样，只说一次 / the same for every response, say it once
        problems.append(storage.LATE)
    if all(b["state"] == "good" for b in batches):
        unknown = explain_early(table, contents, unknown, counts)
    needed = {storage.batch_file(folder, n).name for n in range(len(groups))}
    extra = {p.name for p in folder.glob("*.json.gz")} - {storage.LAST_FILE, storage.DECISION_FILE} - needed
    # 抓完的版本只看列出的文件，多出来的不影响 / a finished version only uses the files in its list, others do not matter
    if extra and len(groups) > 1 and not last:
        problems.append(f"files that are not needed: {', '.join(sorted(extra))}")
    if digests and len(groups) > 1 and set(digests) != needed:
        problems.append(f"{storage.LAST_FILE} lists {len(digests)} files, but {len(needed)} are needed")
    times = [b["fetched_at"] for b in batches if b["fetched_at"]]
    if last and len(times) == len(groups):
        try:
            storage.check_times(last, times)
        except ValueError as e:
            problems.append(f"{storage.LAST_FILE}: {e}")
    finished = storage.was_finished(folder)
    return make_report(table, folder.name, finished, max(times, default=None), batches, counts, unknown, problems, doubts, first_value(contents))


def check_old_file(table):
    """
    Check an old file in data/raw. It can never be complete, because the requests were not saved.
    检查 data/raw 里的旧文件。它没有保存请求，所以最多是无法确认。
    """
    batches, counts, unknown, fetched_at, doubts = [], Counter(), [], None, []
    try:
        doc = storage.read_file(storage.table_file(table))
        storage.check_doc(table, doc)
        fetched_at = doc["fetched_at"]
        doubts = unreadable_dates(doc["indicators"])
        for number, (group, batch) in enumerate(zip(split_indicators(table, doc["indicators"]), doc["results"]), 1):
            found, lost = check_cells(table, group, batch, fetched_at)
            batches.append({"number": number, "state": "good", "reason": "", "fetched_at": None,
                            "indicators": [x["_id"] for x in group]})
            counts += found
            unknown += lost
        problems = []
    except Exception as e:
        problems = [f"the old file is damaged: {type(e).__name__}: {e}"]
    return make_report(table, None, True, fetched_at, batches, counts, unknown, problems,
                       ["old file: the requests and the original responses were not saved", *doubts])


def check_saved(table):
    """
    The reports of everything saved for one table, the newest first
    一张表所有已保存内容的检查结果，新的在前。
    """
    reports = [check_version(table, folder) for folder in storage.all_versions(table)]
    # 记录里有、文件却不见了的版本也要列出 / also list the versions that are known, but whose files are gone
    try:
        gone = {name: storage.gone_reason(table, name)
                for name in storage.known_names(table) if name not in storage.saved_names(table)}
    except ValueError as e:
        gone = {"unknown": str(e)}      # 版本的清单坏了，排在最前 / the list of versions is damaged, this comes first
    lost = {name: make_report(table, name, True, None, [], Counter(), [], [reason]) for name, reason in gone.items()}
    old = lost.pop("old", None)
    reports = sorted([*reports, *lost.values()], key=lambda r: r["version"], reverse=True)
    if storage.table_file(table).exists():
        reports.append(check_old_file(table))
    elif old:
        reports.append({**old, "version": None})
    return reports


def in_use(reports):
    """
    The report of the version that the program really uses: the newest finished one
    程序实际使用的版本：抓完的里面最新的。都没抓完时返回最新的一份。
    """
    return next((r for r in reports if r["finished"]), reports[0])


def show(report):
    """
    Print one report: status, every response, every kind of cell, and what is not known
    显示一份检查结果。
    """
    print(f"{report['version'] or 'old file'}: {report['status'].upper()}, fetched at {report['fetched_at']}")
    for reason in report["reasons"]:
        print("    reason:", reason)
    for b in report["batches"]:
        print(f"    response {b['number']:03}: {b['state']}, {len(b['indicators'])} indicators {b['reason']}")
    for kind, number in report["cells"].items():
        print(f"    {number} cells: {kind}")
    for name, period, areas, reason in report["unknown"][:10]:
        print(f"    missing: {name} {period}, {areas} areas: {reason}")
    if len(report["unknown"]) > 10:
        print(f"    ... and {len(report['unknown']) - 10} more")


def main():
    """
    Return 1 if a table is incomplete or the chosen table is not saved, 2 if it is not in the catalog
    有表不完整、或指定的表没有保存过时返回 1，目录里找不到表返回 2。
    """
    tables = saved_tables()
    if len(sys.argv) > 1:
        found = [t for t in tables if f"{t['code']}:{t['id']}" == sys.argv[1]]
        if not found or len(sys.argv) > 2:
            print("Usage: python completeness.py [DATABASE:TABLE], the table must be in the saved catalog")
            return 2
        reports = check_saved(found[0])
        print(found[0]["path"])
        for report in reports:
            show(report)
        if not reports:
            print("not saved")
        return 1 if not reports or in_use(reports)["status"] == INCOMPLETE else 0
    total = Counter()
    for table in tables:
        reports = check_saved(table)
        if not reports:
            total["not saved"] += 1
            continue
        report = in_use(reports)
        total[report["status"]] += 1
        print(f"{report['status'].upper():10}  {table['code']}:{table['id']}  {table['path']}  {'; '.join(report['reasons'][:3])}")
    print(", ".join(f"{number} {status}" for status, number in total.items()))
    return 1 if total[INCOMPLETE] else 0


if __name__ == "__main__":
    sys.exit(main())

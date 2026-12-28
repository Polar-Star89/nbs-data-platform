"""
Acceptance report for a batch of tables (A17). No request is sent, only the saved files are read.
python acceptance.py 5 --batch 8                 the tables of task 5 are the first batch
python acceptance.py 6 --batch 30                needs the report of batch 8
python acceptance.py 7 --batch target            needs the reports of batch 8 and 30
The reports are saved in data/reports, every run has its own files.

批量验收报告（A17）：不联网，只读已保存的文件。
一个任务就是一批表，任务里没有的表不算进来。报告存在 data/reports，每次运行都是新文件。
"""
import argparse
import json
import sys
from datetime import datetime

import completeness
import original
import replacing
import storage
from config import DATABASES
from fetcher import has_number, is_lost, is_revised, written_number
from report import ESCALATION_ORDER, build_batch_report, write_report_files
from tasks import DONE, FAILED, REUSED, get_task, open_tasks


MISSING = object()      # 新版本里没有这一格，和空值不同 / the new version has no such cell, this is not an empty value


def describe(view, key, name, before, now):
    """
    One line for the report: period, area, indicator, old value and new value
    报告里的一行：期间、地区、指标、旧值和新值。
    """
    indicator_id, area, period = key
    indicators = {i["id"]: i["name"] for i in view["indicators"]}
    areas = {a["code"]: a["chinese"] for a in view["areas"]}
    periods = {p["code"]: p["name"] for p in view["periods"]}
    return (f"period {periods[period]} ({period}), area {areas[area]} ({area}), indicator {indicators.get(indicator_id)} ({indicator_id}): "
            f"{before!r} in {name}, now {'no cell' if now is MISSING else repr(now)}")


NOT_COMPARED = "cannot be compared"


def cannot_compare(table, version, error):
    """
    A saved version cannot be read, so nobody knows what is missing. The batch cannot pass.
    有保存过的版本读不出，说不清少了什么。写明是哪张表的哪个版本，这一批不能通过。
    """
    return f"{table['path'] or table['id']}, version {version} {NOT_COMPARED}: {type(error).__name__}: {error}"


def older_names(table, version):
    """
    Every version older than this one that was ever saved, the newest first. The list of versions and the tasks both know
    them, so a version is not forgotten when its whole folder is gone.
    A version that the user has given up counts too, also a newer one: it is still compared, or its values would be lost unseen.
    version None is the old file, nothing is older.
    比这个版本更旧、曾经保存过的全部版本，新的在前。版本清单和任务记录都查，整个文件夹不见了也不会漏掉。
    用户放弃的版本也算，比它新的也算：仍然要比较，否则它的数值丢了也没人知道。version 是 None 时是旧文件，没有更旧的。
    """
    if version is None:
        return []
    with open_tasks() as conn:
        rows = conn.execute("SELECT DISTINCT version FROM task_tables WHERE source = ? AND table_id = ? AND version IS NOT NULL",
                            (table["code"], table["id"])).fetchall()
    names = {*storage.known_names(table), *(row[0] for row in rows)}
    names = {x for x in names if x != "old" and x < version} | {folder.name for folder in storage.given_up(table)} | {*names} & {"old"}
    return sorted(names - {"old"}, reverse=True) + ["old"] * ("old" in names)


def read_older(table, name):
    """
    Read an older version, also from data/abandoned if the user has given it up
    读取一个更旧的版本。用户放弃的，从 data/abandoned 里读。
    """
    if name == "old":
        return storage.read_file(storage.table_file(table))
    folder = next((x for x in storage.given_up(table) if x.name == name), None)
    if folder is None or name in storage.saved_names(table):
        return storage.load_saved(table, name, copy=True)
    try:
        return storage.load_version(folder, storage.read_history(table).get(name))
    except Exception as e:      # 坏文件什么错都可能出 / a bad file can give any error
        raise ValueError(f"the user gave it up, and it cannot be read in data/abandoned. The batch can only pass after it was restored: {e}")


def refused_before(table, version):
    """
    Was this version refused because it has less, although there is no record that the user accepted it?
    这个版本是不是因为内容变少被拒绝过，却没有用户接受的记录？
    """
    decisions = [x["decision"] for x in storage.read_decisions(storage.table_folder(table) / version)]
    return storage.REFUSED in decisions and replacing.read_accepted(table, version) is None


def accepted_records(table, version):
    """
    {version: record} for this version and all older ones that the user has accepted
    这个版本和更旧的版本里，用户接受过的那些：{版本: 接受记录}。
    """
    names = [f.name for f in storage.list_versions(table) if f.name <= version]
    return {name: record for name in names if (record := replacing.read_accepted(table, name))}


def nothing_accepted():
    """
    The three lists of list_accepted(), still empty
    list_accepted() 的三份清单，还是空的。
    """
    return {"accepted_losses": [], "accepted_blank_losses": [], "accepted_records": []}


def list_accepted(table, version, cells, unexplained):
    """
    What the user accepted and what is still missing in this version, in the words of report.py. Values that are gone and
    cells that were empty before are two lists. Together they are the list that the user has seen.
    cells: the cells of this version. unexplained: cells that came back later and were lost again, they are not accepted.
    用户接受过、这个版本里仍然缺的内容，换成 report.py 的说法。数值消失和原本就没有数值的格子消失分成两份，合起来就是用户看过的清单。
    cells 是这个版本的格子。unexplained 是后来回来过、又再次消失的，不算接受过。
    """
    found = nothing_accepted()
    for name, record in accepted_records(table, version).items():
        count = {"accepted_losses": 0, "accepted_blank_losses": 0}
        for indicator, area, period, before, now in record["gone"] + record["emptied"]:
            key, is_there = (indicator, area, period), (indicator, area, period) in cells
            if key in unexplained or is_there and (now is None or not is_lost(before, cells[key])):
                continue
            # 原来只写着 --、… 或“暂无”的，没有丢掉数值 / a cell that only had a sign like -- had no value to lose
            kind = "accepted_losses" if has_number(before) else "accepted_blank_losses"
            count[kind] += 1
            found[kind].append(f"period {period}, area {replacing.AREAS.get(area) or 'not written'} ({area}), indicator {record['names'].get(indicator)} ({indicator}): "
                               f"{before!r} in {record['old_version']}, now {'no cell' if now is None else repr(now)}, accepted at {record['accepted_at']}")
        found["accepted_records"].append(
            f"accepted at {record['accepted_at']}: {record['old_version']} -> {name}, the list had {len(record['gone']) + len(record['emptied'])} cells, "
            f"{sum(count.values())} are still missing: {count['accepted_losses']} values, {count['accepted_blank_losses']} cells without a value")
    return found


def compare_values(table, version):
    """
    Compare this version with everything older that is saved. Return (lost, revised, accepted), one line for each cell,
    accepted is from list_accepted().
    lost: a value that is gone needs an explanation, the batch cannot pass.
    revised: the website may correct a number, this is only listed.
    accepted: what is gone, but the user has seen the list and accepted it, see replacing.py.
    Only the saved files are read, nothing is changed.
    把这个版本和更旧的保存内容比较，返回（消失的，修订的，用户接受的），一格一行。
    消失的数值必须有解释，这一批不能通过。网站可以修订数值，修订只列出，不拦批次。
    accepted 是虽然消失、但用户看过清单并接受了的，来自 list_accepted()。只读文件，不改动。
    """
    try:
        names = older_names(table, version)
    except ValueError as e:     # 版本清单坏了，不知道有没有漏掉的 / the list of versions is damaged, nobody knows what is missing
        return [cannot_compare(table, version, e)], [], nothing_accepted()
    folders = storage.list_versions(table)
    now = next((f for f in folders if f.name == version), None)
    if now is None:     # 用的是旧文件，没有更旧的可以比 / the old file is used, there is nothing older
        return [], [], nothing_accepted()
    try:
        cells = original.build_table(storage.load_version(now))["cells"]
    except Exception as e:      # 一张表出错，不能让整份报告做不出来 / one bad table must not stop the whole report
        return [cannot_compare(table, version, e)], [], nothing_accepted()
    # 每次接受只对比当时更旧的版本有效 / an accepted list only counts for versions that were older at that time
    accepted_in = {name: {tuple(x[:3]) for x in record["gone"] + record["emptied"]} for name, record in accepted_records(table, version).items()}
    lost, revised, seen_lost, seen_revised, unexplained = [], [], set(), set(), set()
    for name in names:      # 新的在前，几个旧版本都有的格子只列一次 / the newest first, a cell is listed only once
        try:
            before = original.build_table(read_older(table, name))
        except Exception as e:      # 旧内容坏了：说出来，不当作没有差异 / damaged: say it, it does not mean "no difference"
            if storage.is_unclear(table, name):
                e = ValueError(f"nobody knows whether it was ever finished, see the README for what to do with {(storage.table_folder(table) / name).relative_to(storage.DATA)}: {e}")
            lost.append(cannot_compare(table, "old file" if name == "old" else name, e))
            continue
        name = "old file" if name == "old" else name
        for key, value in before["cells"].items():
            now = cells.get(key, MISSING)
            if key not in seen_lost and is_lost(value, None if now is MISSING else now):
                seen_lost.add(key)
                if not any(key in found and (name == "old file" or name < new) for new, found in accepted_in.items()):
                    lost.append(describe(before, key, name, value, now))
                    unexplained.add(key)
            elif written_number(value) is not None and written_number(now) is not None and key not in seen_revised:
                seen_revised.add(key)       # 只和最近的旧数值比 / only compare with the newest older number
                if is_revised(value, now):
                    revised.append(describe(before, key, name, value, now))
    return lost, revised, list_accepted(table, version, cells, unexplained)


def count_missing(cells):
    """
    The three kinds of cells that are not in the saved table, in the same words as completeness.py and missing_parts.
    cells: how many cells of each kind.
    保存的表里没有的格子分三种，说法和 completeness.py、missing_parts 一样：
    早期网站没提供；已停更或超出声明范围；应有但缺失。cells 是每种格子的数量。
    """
    return {"not_offered_cells": cells.get(completeness.NOT_OFFERED, 0), "outside_cells": cells.get(completeness.OUTSIDE, 0),
            "missing_cells": sum(cells.get(kind, 0) for kind in completeness.EXPECTED)}


def table_result(row):
    """
    One table of a task in the words of report.py. Completeness is checked again now, with the saved files.
    把任务里的一张表换成 report.py 的说法。完整性现在重新检查，不照抄任务里的记录。
    """
    table = {"code": row["source"], "id": row["table_id"], "root_id": row["root_id"], "path": row["path"]}
    good = row["status"] in (DONE, REUSED)
    status, reasons, lost, cells = "unknown", ["this table was not handled yet"], [], {}
    revised, accepted = [], nothing_accepted()
    if row["status"] == FAILED:
        status, reasons = "failed", [row["reason"] or "failed"]
    elif good:
        reports = completeness.check_saved(table)
        saved = next((r for r in reports if r["version"] == row["version"]), None)
        if saved is None:
            status, reasons = "failed", ["the saved version is not there any more"]
        else:
            status, reasons = saved["status"], saved["reasons"]
            cells = saved["cells"]
            lost, revised, accepted = compare_values(table, row["version"])
            if not lost and not (row["version"] and older_names(table, row["version"])):
                reasons = [*reasons, "there is no older version to compare with"]
            if status == completeness.INCOMPLETE:       # 不完整已经是没通过的原因，只另外列出比不了的和用户接受过的 / not complete is reason enough, only list what cannot be compared or was accepted
                lost, revised = [x for x in lost if NOT_COMPARED in x], []
            if row["version"] and refused_before(table, row["version"]):
                lost = [*lost, f"{row['path']}, version {row['version']} was refused before, and there is no record that the user accepted it"]
    return {"db_id": row["source"], "table_id": row["table_id"], "name": row["path"], "version_id": row["version"],
            "reused": row["status"] == REUSED, "network_requests": row["requests"], "completeness": status,
            "failure_reason": "; ".join(reasons), "retried": row["tries"] > 1, "retry_succeeded": row["tries"] > 1 and good,
            "unexplained_diff": lost, "value_revisions": revised, **accepted, **count_missing(cells), "elapsed_ms": round(row["seconds"] * 1000)}


def problems_now(file):
    """
    A batch has passed only as long as the versions in use now are good too. Return what is wrong with them.
    file: the report of the batch, its name says which task it was.
    以前通过的批次，要各表现在正在用的版本也没有问题才算数。返回现在有什么问题。file 是那一批的报告，文件名里有任务编号。
    """
    task = get_task(int(file.stem.rsplit("_", 1)[1]))
    if task is None:
        return ["the task of this report is not there any more"]
    found = []
    for row in task["tables"]:
        saved = completeness.check_saved({"code": row["source"], "id": row["table_id"], "root_id": row["root_id"], "path": row["path"]})
        version = completeness.in_use(saved)["version"] if saved else None
        now = table_result({**row, "status": REUSED, "version": version})
        if now["completeness"] != completeness.COMPLETE:
            found.append(f"{row['path']}: version {version} is {now['completeness']}")
        elif now["unexplained_diff"]:
            found.append(f"{row['path']}: version {version}: {now['unexplained_diff'][0]}" +
                         (f" and {len(now['unexplained_diff']) - 1} more" if len(now["unexplained_diff"]) > 1 else ""))
    return found


def last_reports(batch):
    """
    The newest report of every batch that must be passed before this one. If it passed, look at the versions in use now:
    the report of an old task must not open the next batch when newer versions have a problem.
    前面每一批最新的报告。没有报告的，report.py 会说明缺哪一批。通过的还要看现在正在用的版本：
    新版本有问题时，旧任务的报告不能放行下一批。
    """
    found = []
    for name in ESCALATION_ORDER[:ESCALATION_ORDER.index(batch)]:
        files = sorted((storage.DATA / "reports").glob(f"batch_{name}_*.json"))
        if not files:
            continue
        report = json.loads(files[-1].read_text(encoding="utf-8"))
        found.append(report)        # 格式不对的由 report.py 报错 / report.py complains about a wrong format
        passed = isinstance(report, dict) and isinstance(report.get("gate"), dict) and report["gate"].get("passed") is True
        problems = problems_now(files[-1]) if passed else []
        for problem in problems:
            print(f"Batch {name} does not count any more: {problem}")
        if problems:
            found[-1] = {"batch_name": name, "passed": False}
    return found


def make_report(task_id, batch):
    """
    Check all tables of a task and save the report. Return (report, files).
    检查一个任务的全部表并保存报告。
    """
    task = get_task(task_id)
    if task is None:
        raise ValueError(f"There is no task {task_id}")
    results = [table_result(row) for row in task["tables"]]
    report = build_batch_report(batch, [{k: r[k] for k in ("db_id", "table_id", "name")} for r in results], results,
                                # 第一批必须六库都有 / the first batch needs tables of all six databases
                                required_databases=list(DATABASES) if batch == ESCALATION_ORDER[0] else None,
                                previous_batches=last_reports(batch), generated_at=datetime.now().astimezone().isoformat())
    name = f"batch_{batch}_{datetime.now():%Y%m%d_%H%M%S_%f}_task_{task_id}"
    return report, write_report_files(report, storage.DATA / "reports", name)


def main():
    """
    返回退出码：0 这一批通过，1 没通过 / exit code: 0 the batch passed, 1 it did not
    """
    parser = argparse.ArgumentParser(prog="acceptance.py", description="Check a batch of tables and save a report. No request is sent.")
    parser.add_argument("task", type=int, help="number of the task, see python tasks.py")
    parser.add_argument("--batch", choices=ESCALATION_ORDER, required=True)
    args = parser.parse_args()
    try:
        report, files = make_report(args.task, args.batch)
    except ValueError as e:
        parser.error(str(e))
    s = report["summary"]
    print(f"Batch {args.batch}: {s['target_total']} tables, {s['complete_count']} complete, {s['incomplete_count']} incomplete, "
          f"{s['unknown_count']} unknown, {s['failed_count']} failed, {s['reused_count']} reused, {s['total_network_requests']} requests")
    print(f"{s['unexplained_diff_item_count']} values are lost, {s['value_revision_count']} values were revised by the website, "
          f"{s['accepted_loss_count']} lost values and {s['accepted_blank_loss_count']} lost cells without a value were accepted by the user")
    print("PASSED" if report["gate"]["passed"] else f"NOT PASSED: {', '.join(report['gate']['blocking_reasons'])}")
    for path in files.values():
        print(path)
    return 0 if report["gate"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

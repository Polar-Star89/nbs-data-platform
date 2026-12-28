"""
Go on with a table that was not finished. Responses that are already saved and good are not asked again.
接着抓没抓完的表：已保存并核实过的响应不再请求，只补缺少和损坏的。
"""
from datetime import datetime, timedelta

import storage
from completeness import check_file, check_version
from progress import log
from replacing import why_not

# 超过一天的响应不再接着用，免得一张表里混着更新前后的数据
# responses older than one day are not used, or one table could mix old and new data
MAX_AGE = timedelta(days=1)

def good_files(table, folder):
    """
    The numbers of the good responses in a folder that is not finished. Everything is checked again, nothing is trusted.
    Return [] if there is nothing to go on with.
    一个没抓完的文件夹里合格响应的编号，每次都重新检查。没有可以接着用的就返回 []。
    """
    batches = check_version(table, folder)["batches"]
    good = [b for b in batches if b["state"] == "good"]
    # 旧程序没有问过 1948 年的，整张表重新抓，原来的文件夹不动 / without 1948 the whole table is fetched again, the old folder stays as it is
    if any(b["state"] == "late" for b in batches):
        return []
    # 被拒绝过的，或内容变少的，再抓时要重新请求 / refused before, or it has less: ask everything again
    if storage.read_decisions(folder)[-1]["decision"] != storage.STARTED or why_not(table, folder):
        return []
    if not good or good[0]["number"] != 0:
        return []
    age = datetime.now() - datetime.fromisoformat(min(b["fetched_at"] for b in good))
    return [b["number"] for b in good] if timedelta(0) <= age < MAX_AGE else []


def choose_folder(table):
    """
    Which folder do we save into? Finished versions are never changed. If the newest version is not finished and has good
    responses, go on in the same folder. Otherwise start a new one.
    存到哪个文件夹？抓完的版本永远不改。最新版本没抓完、又有合格的响应时，在原文件夹里接着抓，否则新建文件夹。
    """
    newest = next(iter(storage.all_versions(table)), None)
    good = [] if newest is None or storage.was_finished(newest) else good_files(table, newest)
    if not good:
        return storage.new_version(table)
    log(f"    Go on with version {newest.name}, {len(good)} good responses are not asked again")
    return newest


def read_good(table, folder, number, group):
    """
    Return the data of a good saved response, or None. A bad file is renamed, not deleted.
    返回已保存的合格响应里的数据，没有就返回 None。坏文件只改名，不删除。
    """
    state, reason, data, _ = check_file(table, group, folder, number, None)
    if state == "good":
        return data
    if state != "missing":
        path = storage.batch_file(folder, number)
        log(f"    Response {number:03} is {state}, ask again: {reason}")
        path.rename(path.with_name(f"{path.name}.{datetime.now():%Y%m%d_%H%M%S_%f}.bad"))
    return None

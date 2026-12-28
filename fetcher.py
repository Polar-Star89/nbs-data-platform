"""
fetcher the values from a table
"""
import math
import re
import unicodedata
from collections import Counter
from datetime import datetime
from decimal import Decimal

from client import RequestFailed, ask
from config import DATABASES, NATION, PROVINCE_GROUP, PROVINCES

# 每个库的时间编号结尾：年 2025YY，季 202503SS，月 202511MM
YEARLY = ["YY"]
QUARTERLY = [f"{n:02}SS" for n in range(1, 5)]
MONTHLY = [f"{n:02}MM" for n in range(1, 13)]
PERIOD_ENDS = {"3": YEARLY, "2": QUARTERLY, "1": MONTHLY,
               "6": YEARLY, "5": QUARTERLY, "4": MONTHLY}

# 每个库从哪一年开始问。网站的年度库从 1948 年列起，证据在 data/evidence/early_periods 的 027、030 到 033
# the first year to ask for. The yearly databases of the website begin in 1948, see 027 and 030 to 033 in data/evidence/early_periods
FIRST_YEAR = {"3": 1948, "6": 1948, "2": 1949, "5": 1949, "1": 1949, "4": 1949}
# 以前的程序对所有库都从这一年问起 / an older program asked for every database from this year on
OLD_FIRST_YEAR = 1949

# 网站用这些符号表示没有数据，和空值分开统计
SPECIAL_MISSING = {"-", "--", "—", "——", "…", "……", "..."}


def indicator_request(table):
    """
    What we ask for: all indicators of this table
    请求的内容：这张表的全部指标。
    """
    return {"cid": table["id"], "dt": "", "name": ""}


def get_indicators(table):
    """
    What indicators are there in this table? Return the data and the record.
    这张表有哪些指标？返回数据和请求记录。
    """
    return ask("GET", "new/queryIndicatorsByCid", with_record=True, params=indicator_request(table))


def read_indicators(data):
    """
    The list of indicators in the response
    响应里的指标清单。
    """
    # 没有指标就没有东西可抓，算失败 / no indicators means nothing to fetch
    if not isinstance(data, dict) or not data.get("list"):
        raise RequestFailed("No indicators in this table")
    check_indicators(data["list"])
    # 网站自己说有几个，和清单对不上就是分页或截断了 / the website says how many there are; if not all are here, the list was cut off
    if "total" in data and str(data["total"]) != str(len(data["list"])):
        raise RequestFailed(f"The website has {data['total']} indicators, but {len(data['list'])} are in the list")
    return data["list"]


def value_request(table, indicator_ids, year, first=None):
    """
    What we ask for: these indicators, all periods up to this year, all areas
    first: only to recognize the requests of an older program, see OLD_FIRST_YEAR
    请求的内容：这些指标，到这一年为止的全部期间，全部地区。
    first 只用来认出旧程序的请求，见 OLD_FIRST_YEAR。
    """
    is_province = DATABASES[table["code"]][2]
    return {
        "cid": table["id"],
        "rootId": table["root_id"],
        "indicatorIds": indicator_ids,
        "dts": [period_range(table["code"], year, first)],
        "das": PROVINCES if is_province else NATION,
        "daCatalogId": PROVINCE_GROUP if is_province else "",
        "showType": "3" if is_province else "1",
    }


def get_values(table, indicator_ids):
    """
    What are the values of these indicators? Return the data and the record.
    这些指标的数值是多少？返回数据和请求记录。
    """
    return ask("POST", "stream/esData", with_record=True, json=value_request(table, indicator_ids, datetime.now().year))


def all_periods(code, year, first=None):
    """
    All period codes of one database, from its first year to this year. first: another first year.
    一个库的全部期间编号，从它的第一年到这一年。first 是另外指定的第一年。
    """
    return [f"{y}{end}" for y in range(first or FIRST_YEAR[code], year + 1) for end in PERIOD_ENDS[code]]


def period_range(code, year, first=None):
    """
    The range to ask for: from the first to the last period, for example 1948YY-2026YY
    请求的期间范围：从第一期到最后一期。
    """
    periods = all_periods(code, year, first)
    return f"{periods[0]}-{periods[-1]}"


def is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def is_special(value):
    return isinstance(value, str) and value.strip() in SPECIAL_MISSING


def read_number(value):
    """
    Turn a value into a number. Return (number, None) or (None, reason).
    """
    # True 会被 Python 当成 1，"1_2" 会被当成 12，所以只收普通写法
    if isinstance(value, float):
        return (value, None) if math.isfinite(value) else (None, "not a number")
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+(\.[0-9]+)?", value.strip()):
        exact = Decimal(value.strip())
    elif isinstance(value, int) and not isinstance(value, bool):
        exact = Decimal(value)
    else:
        return None, "not a number"
    # 浮点数只有约 16 位有效数字。存进去会变样的，不悄悄改，交给人看
    try:
        number = float(exact)
    except OverflowError:
        return None, "cannot be stored exactly"
    if not math.isfinite(number) or Decimal(repr(number)) != exact:
        return None, "cannot be stored exactly"
    return number, None


def is_number(value):
    """
    0, negative numbers and decimals are numbers, also with more digits than a float can keep
    0、负数、小数都是数值，位数太多、浮点数存不下的也算。
    """
    return read_number(value)[1] != "not a number"


# 数值的其他写法：1,234、１２３、1e5、.5、12*、<0.1、约5 / other ways to write a number
WRITTEN = re.compile(r"[<>≤≥~≈约]*([+-]?([0-9]+\.?[0-9]*|\.[0-9]+)(e[+-]?[0-9]+)?)[^\w\s]*", re.IGNORECASE)


def written_number(value):
    """
    The number in this text, also if it is written in another way. None if a person would not read it as one number.
    It is only used to compare, the original text is never changed.
    这段文字表示的数值，其他写法也认。看不出是一个数值时返回 None。只用来比较，原文从不改写。
    """
    if is_number(value):
        return Decimal(str(value).strip())
    if not isinstance(value, str):
        return None
    # 全角变半角，去掉空格和千位逗号 / full-width characters become normal ones, without spaces and commas
    found = WRITTEN.fullmatch(re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", value).replace("\u2212", "-")))
    return Decimal(found[1]) if found else None


def is_lost(before, now):
    """
    Is the value gone? A number became empty, "--" or another text, or a text became empty.
    A number that became another number is a correction of the website, it is not lost.
    Both the check before a new version is used and the acceptance report ask here.
    数值变成空值、-- 或其他文字，或者文字变成空值，都算消失。数值变成另一个数值是网站修订，不算消失。
    换新版本之前的检查和验收报告都用这一个判断。
    """
    if is_number(before):
        return not is_number(now)
    if written_number(before) is not None:
        return written_number(now) is None
    if isinstance(before, str) and any(c.isdigit() for c in before):        # 例如“12-15” / for example "12-15"
        return not (isinstance(now, str) and any(c.isdigit() for c in now))
    return not is_blank(before) and is_blank(now)


def is_revised(before, now):
    """
    A number became another number. 1.50 and 1.5 are the same number.
    数值变成了另一个数值。1.50 和 1.5 是同一个数。
    """
    before, now = written_number(before), written_number(now)
    return before is not None and now is not None and before != now


def to_number(value):
    """
    Turn a value into a number. Return None if it cannot be used.
    """
    return read_number(value)[0]


def get_area(v):
    """
    Area code: "da" in national data, "areaCode" in province data
    """
    codes = [v[k] for k in ("da", "areaCode") if v.get(k) not in (None, "")]
    if not codes:
        return None
    # 两个字段不一致，或不是文字：原样写出来，它不会等于任何正常编号
    if not all(isinstance(c, str) and c == codes[0] for c in codes):
        return f"bad area {codes}"
    return codes[0]


def split_indicators(table, indicators):
    """
    Split the indicators into groups, one request for each group
    """
    size = 1 if DATABASES[table["code"]][2] else 50     # 分省：每次问 1 个指标，同时要 31 个省
    return [indicators[i:i + size] for i in range(0, len(indicators), size)]


def check_indicators(indicators):
    """
    Every indicator needs its own id
    """
    if not isinstance(indicators, list) or not indicators:
        raise RequestFailed("No indicators in this table")
    ids = [x.get("_id") if isinstance(x, dict) else None for x in indicators]
    if not all(isinstance(i, str) and i for i in ids):
        raise RequestFailed("Indicator has no id")
    if len(set(ids)) != len(ids):
        raise RequestFailed("Duplicate indicator id")
    for x in indicators:
        if not isinstance(x.get("du"), str) or not x["du"].strip() or not isinstance(x.get("du_name"), str):
            raise RequestFailed(f"Indicator has no unit code: {x['_id']}")


def check_batch(table, indicators, batch, year=None):
    """
    Check one response: is it what we asked for?
    year: the year when it was fetched, this year if it is not given. 抓取的年份，不写就是今年。
    Return how many values can be used.
    检查一个响应是不是我们要的内容，返回能用的数值个数。
    """
    if not isinstance(batch, list) or not batch:
        raise RequestFailed("Empty response")
    # 单位编号和单位名称都要和指标一致
    units = {x["_id"]: (x["du"], x["du_name"].strip()) for x in indicators}
    areas = known_areas(table)
    periods = set(all_periods(table["code"], year or datetime.now().year))
    found = set()       # 出现过的指标
    keys = set()        # 出现过的 指标 + 地区 + 期间，用来查重复 / every cell we have seen, to find duplicates
    rows = Counter()    # 每个指标在每一期里返回了几条 / how many values each indicator has in each period
    count = 0
    for period in batch:
        if not isinstance(period, dict) or not isinstance(period.get("values"), list):
            raise RequestFailed("Unexpected period structure")
        code = period.get("code")
        if not isinstance(code, str) or code not in periods:
            raise RequestFailed(f"Wrong period code: {code}")
        for v in period["values"]:
            if not isinstance(v, dict) or "value" not in v or not isinstance(v.get("_id"), str) \
                    or not isinstance(v.get("i_showname"), str) or not isinstance(v.get("du_name"), str):
                raise RequestFailed("Unexpected value structure")
            if v["_id"] not in units:
                raise RequestFailed(f"Wrong indicator: {v['_id']}")
            if v.get("catalogid") != table["id"]:
                raise RequestFailed(f"Value comes from another table: {v.get('catalogid')}")
            if (v.get("du"), v["du_name"].strip()) != units[v["_id"]]:
                raise RequestFailed(f"Unit does not match the indicator: {v['du_name']}")
            found.add(v["_id"])
            rows[v["_id"], code] += 1
            area = get_area(v)
            # 同一格出现两次就不知道该用哪一个，也还原不了原表，空值也一样
            # the same cell twice: nobody knows which one is right, and the table cannot be built again. Also for empty values
            key = (v["_id"], area, code)
            if area is not None and key in keys:
                raise RequestFailed(f"Duplicate value: {key}")
            keys.add(key)
            # 空值可能不带地区，例如表开始之前的月份，这是正常的 / empty values can come without an area, this is normal
            if is_blank(v["value"]) or is_special(v["value"]):
                continue
            if area not in areas:
                raise RequestFailed(f"Unknown area code: {area}")
            # 不是数字或没有单位的值不在这里丢掉，原样保存，清洗时再隔离
            if to_number(v["value"]) is not None and v["du_name"].strip():
                count += 1
    # 没写地区的空值也占一格。一个指标在一期里的条数比地区还多，就是同一格返回了两次
    # an empty value without an area is a cell too. More values than areas in one period means that a cell came twice
    for (indicator, code), number in rows.items():
        if number > len(areas):
            raise RequestFailed(f"Duplicate value: {number} values of {indicator} in {code}, but there are {len(areas)} areas")
    if found != set(units):
        raise RequestFailed(f"{len(units) - len(found)} indicators are missing")
    return count


def first_period(batch):
    """
    The first period with any content. Before it, the table has not started yet.
    """
    return min((p["code"] for p in batch if any(not is_blank(v["value"]) for v in p["values"])), default=None)


def find_gaps(table, results, year):
    """
    Which whole periods are missing in the middle or at the end?
    year: the year when the table was fetched.
    Only report them. Nothing is filled in.
    """
    starts = [first_period(batch) for batch in results]
    if not any(starts):
        return []
    first = min(s for s in starts if s)
    gaps = set()
    for batch, start in zip(results, starts):
        seen = {p["code"] for p in batch}
        empty = {p["code"] for p in batch if not p["values"]}
        for code in all_periods(table["code"], year):
            if code >= first and code not in seen:
                gaps.add(code)      # 整期没有返回
            elif start and code >= start and code in empty:
                gaps.add(code)      # 返回了期间，但里面什么都没有
    return sorted(gaps)


def known_areas(table):
    """
    Every indicator should have all of these areas in one period
    """
    return {x["value"] for x in (PROVINCES if DATABASES[table["code"]][2] else NATION)}


def find_covered(table, results):
    """
    Which (period, indicator, area) did the source really return?
    An empty value counts, but only if it says which area it is.
    """
    # 用集合，同一个地区重复很多行也只算一个
    areas = known_areas(table)
    return {(p["code"], v["_id"], get_area(v)) for batch in results for p in batch for v in p["values"]
            if get_area(v) in areas}


def find_incomplete(table, results):
    """
    The period is there, but an indicator or some areas are missing.
    Return a list of (period, indicator id, how many areas we got).
    """
    got = Counter((code, i) for code, i, _ in find_covered(table, results))
    found = []
    for batch in results:
        start = first_period(batch)
        ids = {v["_id"] for p in batch for v in p["values"]}
        # 表开始之前的空值可以没有地区，不用检查
        codes = {p["code"] for p in batch if p["values"] and start and p["code"] >= start}
        found += [(code, i, got[code, i]) for code in codes for i in ids
                  if got[code, i] < len(known_areas(table))]
    return sorted(found)


def find_missing_cells(table, indicators, results, year):
    """
    Every single (period, indicator, area) that the source did not return
    """
    ids = [x["_id"] for x in indicators]
    parts = [(code, i) for code in find_gaps(table, results, year) for i in ids]
    parts += [(code, i) for code, i, _ in find_incomplete(table, results)]
    return {(code, i, area) for code, i in parts for area in known_areas(table)} - find_covered(table, results)


def describe_missing(table, results, year):
    """
    Everything that is missing, as short texts
    """
    return find_gaps(table, results, year) + [
        f"{code} {indicator_id} ({got} of {len(known_areas(table))} areas)"
        for code, indicator_id, got in find_incomplete(table, results)]


def check_table(table, indicators, results, year=None):
    """
    Check a whole table. Return how many values can be used.
    """
    check_indicators(indicators)
    groups = split_indicators(table, indicators)
    if not isinstance(results, list) or len(results) != len(groups):
        raise RequestFailed("Wrong number of responses")
    count = sum(check_batch(table, group, batch, year) for group, batch in zip(groups, results))
    if count == 0:
        raise RequestFailed("No usable numbers in this table")
    return count


def fetch_table(table, keep=lambda number, record: None, saved=lambda number, group: None):
    """
    Fetch a whole table: first the indicators (number 0), then the values in groups (1, 2, 3 ...).
    keep(number, record) is called for every new response that passed the check.
    saved(number, group) returns the data of a response that is already saved and good, or None.
    Return indicators + values
    抓取整张表：先指标清单（0），再分组抓数值（1、2、3……）。
    每个检查通过的新响应都交给 keep 保存。已经存好的由 saved 返回，不再请求。
    """
    indicators, record, results = saved(0, None), None, []
    is_new = indicators is None
    if is_new:
        indicators, record = get_indicators(table)
    try:
        indicators = read_indicators(indicators)
        if is_new:
            keep(0, record)
        for number, group in enumerate(split_indicators(table, indicators), 1):
            batch = saved(number, group)
            if batch is not None:
                results.append(batch)
                continue
            batch, record = get_values(table, [x["_id"] for x in group])
            results.append(batch)
            check_batch(table, group, batch)        # 发现问题就停，不再多发请求 / stop at the first problem, send no more requests
            keep(number, record)
        check_table(table, indicators, results)
    except RequestFailed as e:
        # 没通过检查的响应也留下原文 / keep the text of the bad response too
        e.evidence = {"indicators": indicators, "results": results, "last_record": record}
        raise
    return indicators, results


if __name__ == "__main__":
    table = {"id": "6331ad868e8b4f55b8e9b6e765609ce1", "code": "3",
             "root_id": "884c062607104a91967b22742537f44f"}
    # 单独运行也要遵守 lock.py 的规则 / also a single run has to follow the rules of lock.py
    from lock import clear_failures, count_failure, online

    with online():
        try:
            indicators, results = fetch_table(table)
        except RequestFailed:
            count_failure()
            raise
        clear_failures()
    for period in results[0][:3]:
        for v in period["values"]:
            print(period["name"], v["i_showname"], v["value"])

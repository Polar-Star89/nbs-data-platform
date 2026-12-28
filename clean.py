"""
Clean the data: turn one saved table into simple rows
"""
import re
import sys

from catalog import saved_tables
from config import YEAR
from fetcher import all_periods, get_area, is_blank, is_special, known_areas, read_number
from storage import load_checked


def parse_period(code):
    """
    2025YY -> ("2025", "year")
    202503SS -> ("2025Q3", "quarter")
    202511MM -> ("2025-11", "month")
    Return (None, None) if the code is wrong. We do not guess.
    """
    # 括号把年份、期数、结尾分开，例如 2025、03、SS
    found = re.fullmatch(r"([0-9]{4})([0-9]{2})?(YY|SS|MM)", code) if isinstance(code, str) else None
    # 只有年度库有 1948 年 / only the yearly databases have 1948
    if not found or not (1948 if found[3] == "YY" else 1949) <= int(found[1]) <= YEAR:
        return None, None
    year, number, end = found.groups()
    if end == "YY" and number is None:
        return year, "year"
    if end == "SS" and number and 1 <= int(number) <= 4:
        return f"{year}Q{int(number)}", "quarter"
    if end == "MM" and number and 1 <= int(number) <= 12:
        return f"{year}-{number}", "month"
    return None, None


# 基期的完整写法，例如 上年同月=100、1978年=100
BASE = r"[^()=,;_]+=[0-9.]+"
# 说明这是变化幅度，不是指数本身
GROWTH = "增长|增减|增速|增幅|涨跌|涨幅|跌幅|降幅|升幅|变动率|变化率"


def tidy(text):
    """
    Remove spaces and use one kind of brackets, commas and equal sign
    """
    text = re.sub(r"\s", "", str(text or ""))
    return text.translate(str.maketrans("（）[]【】＝，、；;％", "()()()=,,,,%"))


def read_name(name, unit):
    """
    Split a name like "价格指数 (上年=100) (%)" and check every part in the brackets.
    Return (bases, None), or (None, reason) if there is anything we do not understand.
    """
    outside = re.sub(r"\([^()]*\)", "", name)
    if re.search(r"[()]", outside):
        return None, f"cannot read the brackets in {name}"
    if re.search("=|为100", outside):
        return None, f"cannot read the base in {name}"
    bases = set()
    for inside in re.findall(r"\(([^()]*)\)", name):
        # 单位本身可能带逗号，所以先整段比较，再拆开
        for part in [inside] if inside == unit else inside.split(","):
            if re.fullmatch(BASE, part):
                bases.add(part)
            elif part != unit and not re.fullmatch("[0-9年月季度至~—–-]*", part):    # 年份范围不影响单位
                return None, f"the name says {part}, but the unit is {unit}"
    return bases, None


def find_unit(name, unit, indicator):
    """
    What does the unit really mean? Use only what the website says.
    Return (standard unit, None), or (None, reason) if a person must check it.
    We accept a unit only if we understand every part and all parts agree.
    The value is never converted.
    """
    short = tidy(unit)
    # 名称有两处：数值旁边的，和指标清单里的。两处都要核对
    names = sorted({tidy(name), tidy(indicator.get("i_showname"))} - {""})
    bases = set()
    for n in names:
        found, reason = read_name(n, short)
        if reason:
            return None, reason
        bases |= found
    # 单位和其他说明里的基期，必须是完整的写法
    fields = ["kj1_name", "kj2_name", "kj3_name", "dp_name", "ek_name", "ek_dp_name"]
    notes = [part for field in fields for part in tidy(indicator.get(field)).split("_")]
    for text in [short, *notes]:
        if re.fullmatch(BASE, text):
            bases.add(text)
        elif re.search("=|为100", text):
            return None, f"cannot read the base in {text}"

    if len(bases) > 1:
        return None, "different bases: " + ", ".join(sorted(bases))
    if bases:
        base = bases.pop()
        if not base.endswith("=100"):
            return None, f"the base is not 100: {base}"
        if short not in ("%", base):
            return None, f"base is {base}, but the unit is {unit}"
        if any(re.search(GROWTH + "|同比|环比", text) for text in [*names, *notes]):
            return None, f"both a growth rate and a base: {base}"
        return f"指数（{base}）", None
    # 指数的增长率是普通百分比，不需要基期。其他指数一定要有基期
    if any("指数" in n and not re.search(GROWTH, n) for n in [*names, short]):
        return None, "index without a base"
    return unit, None


def clean_table(doc):
    """
    Put every value into one of four groups:
    rows      normal numbers, one value becomes one row
    problems  values that cannot be used, with the reason
    special   the source uses a symbol such as "--" for no data
    blank     empty values, only (indicator, area, period) is kept
    Every row has the unit of the website (unit) and what it means (unit_std).
    unit_std is None if it must be checked, unit_note says why.
    """
    source = doc["table"]["code"]
    areas = known_areas(doc["table"])
    periods = set(all_periods(source, YEAR))    # 这个库可以有的时间编号，年度库里不会有月份
    data = {"rows": [], "problems": [], "special": [], "blank": []}
    keys = set()
    indicators = {x["_id"]: x for x in doc.get("indicators", [])}
    units = {}      # 同一个指标只判断一次单位
    total = 0
    for result in doc["results"]:
        for period in result:
            # 时间编号可能没有，或不是文字，这时写出它原来的样子
            code = period.get("code")
            code = code if isinstance(code, str) else repr(code)
            period_std, frequency = parse_period(code)
            for v in period["values"]:
                total += 1
                key = (v["_id"], get_area(v), code)
                # 空值不补零。它可以没有地区，但不能是错的地区
                if is_blank(v["value"]) and code in periods and key[1] in areas | {None}:
                    data["blank"].append(key)
                    continue
                row = {
                    "source": source,       # 来源库编号
                    "indicator_id": key[0],
                    "name": v["i_showname"].strip(),
                    "unit": v["du_name"].strip(),
                    "period": code,             # 来源的原码
                    "period_std": period_std,   # 标准写法
                    "frequency": frequency,
                    "area": key[1],
                    "value": v["value"],    # 先放原文，确认没问题再换成数字
                }
                number, reason = read_number(v["value"])
                if code not in periods:
                    data["problems"].append({**row, "reason": "wrong period"})
                elif is_special(v["value"]):
                    # 仍算特殊缺失，只计一次；地区不认识时一起写明
                    reason = "special missing" if row["area"] in areas else "special missing, unknown area"
                    data["special"].append({**row, "reason": reason})
                elif row["area"] not in areas:
                    data["problems"].append({**row, "reason": "unknown area"})
                elif number is None:
                    data["problems"].append({**row, "reason": reason})
                elif not row["unit"]:
                    data["problems"].append({**row, "reason": "no unit"})
                elif key in keys:
                    data["problems"].append({**row, "reason": "duplicate"})
                else:
                    keys.add(key)
                    about = (key[0], row["name"], row["unit"])
                    if about not in units:
                        units[about] = find_unit(row["name"], row["unit"], indicators.get(key[0], {}))
                    unit_std, unit_note = units[about]
                    data["rows"].append({**row, "value": number, "unit_std": unit_std, "unit_note": unit_note})
    # 对账：每个原始值都必须有去处
    if total != sum(len(group) for group in data.values()):
        raise ValueError("some values were lost")
    return data


def units_to_check(data):
    """
    Units that a person must check, as short texts
    """
    return sorted({f"{r['indicator_id']} {r['name']}: {r['unit_note']}" for r in data["rows"] if r["unit_note"]})


def summary(data):
    total = sum(len(group) for group in data.values())
    return (f"{total} values = {len(data['rows'])} rows + {len(data['blank'])} blank + "
            f"{len(data['special'])} special missing + {len(data['problems'])} problems")


if __name__ == "__main__":
    fails = 0
    for table in saved_tables():
        doc, problem = load_checked(table)
        if problem == "not saved":
            continue
        if problem:
            fails += 1
            print("Failed:", table["path"], "-", problem)
            continue
        data = clean_table(doc)
        print(summary(data), "-", table["path"])
        for p in data["problems"] + data["special"]:
            print("    ", p["reason"], p["indicator_id"], p["area"], p["period"], repr(p["value"]))
        for text in units_to_check(data):
            print("     check the unit:", text)
    sys.exit(1 if fails else 0)

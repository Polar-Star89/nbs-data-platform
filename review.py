"""
Show numbers that do not match when we calculate them again.
Only show them. The source values are never changed.

Assumption: the source rounds every number to the decimals it shows
(num_accuracy_value in the file). A difference is reported only when
rounding cannot explain it.
"""
import re

from clean import clean_table
from sample import SAMPLES, find_table
from storage import load_checked, table_file

AGE_TABLE = SAMPLES[0]          # 年度：人口年龄结构和抚养比
INCOME_TABLE = SAMPLES[3]       # 季度：全国居民人均收入情况

YOUNG, MIDDLE, OLD = "0-14岁人口 (万人)", "15-64岁人口 (万人)", "65岁及以上人口 (万人)"
RATIOS = {
    "总抚养比 (%)": [YOUNG, OLD],
    "少儿抚养比 (%)": [YOUNG],
    "老年抚养比 (%)": [OLD],
}
MEDIAN = "居民人均可支配收入中位数累计值 (元)"
MEDIAN_GROWTH = "居民人均可支配收入中位数累计增长 (%)"


def read_table(doc, names):
    """
    Return {indicator name: {period: row}} and notes.
    A name must belong to exactly one indicator, otherwise we do not guess.
    """
    # 四舍五入最多差多少：保留 1 位小数就是 0.05
    error = {x["_id"]: 0.5 / 10 ** int(x["num_accuracy_value"]) for x in doc["indicators"]
             if re.fullmatch("[0-9]", str(x.get("num_accuracy_value")))}
    ids = {name: [x["_id"] for x in doc["indicators"] if x["i_showname"].strip() == name] for name in names}
    data = {name: {} for name in names}
    for row in clean_table(doc)["rows"]:
        if row["name"] in ids and ids[row["name"]] == [row["indicator_id"]] \
                and row["indicator_id"] in error:
            data[row["name"]][row["period"]] = {**row, "error": error[row["indicator_id"]]}
    notes = [f"Not checked: {len(found)} indicators are named {name}"
             for name, found in ids.items() if len(found) != 1]
    notes += [f"Not checked: decimals of {name} are not known"
              for name, found in ids.items() if len(found) == 1 and found[0] not in error]
    return data, notes


def compare(doc, row, tops, bottom, minus=0):
    """
    Compare row with sum(tops) / bottom * 100 - minus
    Return (difference, note). Both are None if the numbers match.
    """
    # 分母是 0 或负数时不能计算，只提示
    if bottom["value"] - bottom["error"] <= 0:
        return None, f"Not checked: {row['name']} {row['period']}, the denominator is {bottom['value']}"
    top = sum(x["value"] for x in tops)
    top_error = sum(x["error"] for x in tops)
    calculated = top / bottom["value"] * 100 - minus
    # 考虑四舍五入后，计算结果可能的最小值和最大值
    ends = [(top + a) / (bottom["value"] + b) * 100 - minus
            for a in (-top_error, top_error) for b in (-bottom["error"], bottom["error"])]
    tiny = 1e-9     # 小数计算本身的误差
    if min(ends) - row["error"] - tiny <= row["value"] <= max(ends) + row["error"] + tiny:
        return None, None
    return {"file": table_file(doc["table"]).name, "indicator_id": row["indicator_id"],
            "name": row["name"], "area": row["area"], "period": row["period"],
            "source_value": row["value"], "calculated": round(calculated, 3),
            "inputs": [(x["indicator_id"], x["period"], x["value"]) for x in tops + [bottom]]}, None


def check_ratios(doc):
    """
    Dependency ratio = young or old people / people aged 15-64 * 100
    """
    data, notes = read_table(doc, [YOUNG, MIDDLE, OLD, *RATIOS])
    results = []
    for name, parts in RATIOS.items():
        for period, row in data[name].items():
            inputs = [data[x].get(period) for x in parts + [MIDDLE]]
            if None not in inputs:
                results.append(compare(doc, row, inputs[:-1], inputs[-1]))
    return [d for d, _ in results if d], notes + [n for _, n in results if n]


def check_growth(doc):
    """
    Growth = this year / same period last year * 100 - 100
    """
    data, notes = read_table(doc, [MEDIAN, MEDIAN_GROWTH])
    results = []
    for period, row in data[MEDIAN_GROWTH].items():
        now = data[MEDIAN].get(period)
        last_year = data[MEDIAN].get(str(int(period[:4]) - 1) + period[4:])
        if now and last_year:
            results.append(compare(doc, row, [now], last_year, minus=100))
    return [d for d, _ in results if d], notes + [n for _, n in results if n]


def find_differences():
    """
    Return differences and notes
    """
    differences, notes = [], []
    for sample, check in ((AGE_TABLE, check_ratios), (INCOME_TABLE, check_growth)):
        table = find_table(*sample)
        doc, problem = load_checked(table)
        if problem:
            raise SystemExit(f"Cannot review {table['path']}: {problem}")
        found, more = check(doc)
        differences += found
        notes += more
    return differences, notes


if __name__ == "__main__":
    differences, notes = find_differences()
    for d in differences:
        print(f"{d['period']} {d['name']}: source {d['source_value']}, calculated {d['calculated']}")
        print(f"    file {d['file']}, indicator {d['indicator_id']}, area {d['area']}")
        for indicator_id, period, value in d["inputs"]:
            print(f"    from {indicator_id} {period} {value}")
    for note in notes:
        print(note)
    print(f"{len(differences)} differences, {len(notes)} notes. "
          "The reason is not known. Source values are not changed.")

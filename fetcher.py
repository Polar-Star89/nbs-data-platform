"""
fetcher the values from a table
"""
from client import ask
from config import DATABASES, NATION, PROVINCE_GROUP, PROVINCES


def get_indicators(table):
    """
    What indicators are there in this table?
    """
    return ask("GET", "new/queryIndicatorsByCid",
               params={"cid": table["id"], "dt": "", "name": ""})["list"]


def get_values(table, indicator_ids):
    """
    What are the values of these indicators?
    """
    _, period, is_province = DATABASES[table["code"]]
    return ask("POST", "stream/esData", json={
        "cid": table["id"],
        "rootId": table["root_id"],
        "indicatorIds": indicator_ids,
        "dts": [period],
        "das": PROVINCES if is_province else NATION,
        "daCatalogId": PROVINCE_GROUP if is_province else "",
        "showType": "3" if is_province else "1",
    })


def fetch_table(table):
    """
    values from a table
    return indicators + values
    """
    indicators = get_indicators(table)
    ids = [x["_id"] for x in indicators]
    is_province = DATABASES[table["code"]][2]
    size = 1 if is_province else 50          # 分省：每次问 1 个指标，同时要 31 个省
    results = []
    for i in range(0, len(ids), size):
        results.append(get_values(table, ids[i:i + size]))
    return indicators, results


if __name__ == "__main__":
    table = {"id": "6331ad868e8b4f55b8e9b6e765609ce1", "code": "3",
             "root_id": "884c062607104a91967b22742537f44f"}
    indicators, results = fetch_table(table)
    for period in results[0][:3]:
        for v in period["values"]:
            print(period["name"], v["i_showname"], v["value"])

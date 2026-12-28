"""
离线预览一个已归档版本的原表：只在内存中筛选和分页，不清洗、不写文件、不联网。
Preview one archived version of a raw table offline: filter and paginate in memory only, with no cleaning,
no file writes and no network calls.

输入是已还原的原表字典，读取归档由调用方负责；返回内容全部是副本，修改它不影响输入。
The input is an already reconstructed raw table; reading the archive is the caller's job. Everything returned is
a copy, so changing it never affects the input.
"""
from copy import deepcopy
from datetime import datetime

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 500

META_FIELDS = ("db_id", "table_id", "table_name", "version_id", "source", "headers", "annotations")
ROW_FIELDS = ("indicator_id", "indicator_name", "area_code", "area_name", "period_code", "period_name", "value", "unit")
# 单位不参与关键字搜索 / the unit is not part of the keyword search
KEYWORD_FIELDS = tuple(name for name in ROW_FIELDS if name != "unit")


class PreviewValidationError(ValueError):
    """
    参数或表结构不合法。field 是出错字段，code 是稳定错误码，message 是双语说明。
    An argument or the table structure is invalid. field is the failing field, code is a stable error code and
    message is a bilingual explanation.

    错误码：missing、wrong_type、not_integer、out_of_range。
    Error codes: missing, wrong_type, not_integer, out_of_range.
    """

    def __init__(self, field, code, message):
        """保存字段、错误码和说明 / Keep the field, the error code and the message."""
        super().__init__(f"{field}: {message}")
        self.field = field
        self.code = code
        self.message = message


def _check_table(table):
    """
    检查表结构。缺字段时报错而不是补空值，以免把“没有提供”显示成“原值为空”。
    Check the table structure. A missing field is an error and is never filled with None, so that "not provided"
    cannot be shown as "the raw value is empty".
    """
    if not isinstance(table, dict):
        raise PreviewValidationError("table", "wrong_type", "必须是字典 / must be a dict")
    for name in (*META_FIELDS, "rows"):
        if name not in table:
            raise PreviewValidationError(name, "missing", "原表缺少此字段 / the raw table lacks this field")
    if not isinstance(table["rows"], (list, tuple)):
        raise PreviewValidationError("rows", "wrong_type", "必须是列表 / must be a list")
    for number, row in enumerate(table["rows"]):
        if not isinstance(row, dict):
            raise PreviewValidationError(f"rows[{number}]", "wrong_type", "必须是字典 / must be a dict")
        for name in ROW_FIELDS:
            if name not in row:
                raise PreviewValidationError(f"rows[{number}].{name}", "missing",
                                             "数据行缺少此字段 / the row lacks this field")


def _check_integer(field, value, highest=None):
    """
    检查分页参数是不小于 1 的整数，且不超过上限（如有）。布尔值不算整数。
    Check that a pagination argument is an integer of at least 1 and within the upper limit, if any. A boolean is
    not accepted as an integer.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise PreviewValidationError(field, "not_integer", "必须是整数 / must be an integer")
    if value < 1 or (highest is not None and value > highest):
        text = "必须不小于 1 / must be at least 1" if highest is None else \
            f"必须在 1 到 {highest} 之间 / must be between 1 and {highest}"
        raise PreviewValidationError(field, "out_of_range", text)


def _read_choices(field, values):
    """
    把一个多选筛选条件整理成去重后的新列表，空列表表示不筛选。
    Turn one multi-value filter into a new list without duplicates; an empty list means no filter.

    单个字符串会报错，否则会被逐字拆开。空字符串和 None 选项视为未选择。
    A bare string is rejected, because it would be split into characters. Empty strings and None count as not selected.
    """
    if values is None:
        return []
    if isinstance(values, (set, frozenset)):
        # 集合没有顺序，排序后回显才稳定 / a set has no order, so sort it to make the echo stable
        values = sorted(values, key=str)
    elif not isinstance(values, (list, tuple)):
        raise PreviewValidationError(field, "wrong_type",
                                     "必须是列表、元组或集合 / must be a list, a tuple or a set")
    for value in values:
        if value is not None and not isinstance(value, str):
            raise PreviewValidationError(field, "wrong_type", "每个选项必须是文本 / every choice must be text")
    return list(dict.fromkeys(value for value in values if value))


def _read_keyword(keyword):
    """
    去掉关键字首尾空白，空关键字表示不筛选。
    Trim the whitespace around the keyword; an empty keyword means no filter.
    """
    if keyword is None:
        return ""
    if not isinstance(keyword, str):
        raise PreviewValidationError("keyword", "wrong_type", "必须是文本 / must be text")
    return keyword.strip()


def _list_choices(rows, key_field, name_field, key_label):
    """
    按来源顺序列出不重复的筛选选项。同一代码若有不同名称，各列一项，不替来源做取舍。
    List the distinct filter choices in source order. If one code has several names, each is listed, without
    deciding which one is right on behalf of the source.
    """
    pairs = dict.fromkeys((row[key_field], row[name_field]) for row in rows)
    # 来源未写明代码和名称的行无法被选中，不列为选项 / rows with neither code nor name cannot be selected, so list no choice
    return [{key_label: key, "name": name} for key, name in pairs if key or name]


def _has_keyword(row, keyword):
    """
    判断一行的代码、名称或原值是否包含关键字，不区分大小写。None 不参与匹配。
    Tell whether a code, a name or the raw value of a row contains the keyword, ignoring case. None never matches.
    """
    return any(row[name] is not None and keyword in str(row[name]).casefold() for name in KEYWORD_FIELDS)


def filter_rows(table, periods=None, areas=None, indicators=None, keyword=None):
    """
    只筛选，不分页，返回（生效的条件，符合的行）。逐个数值和原表两种视图共用，命中数才会一致。
    Only filter, no pages. Return (the active filters, the rows that match). Both views use it, so their numbers agree.
    """
    filters = {
        "periods": _read_choices("periods", periods),
        "areas": _read_choices("areas", areas),
        "indicators": _read_choices("indicators", indicators),
        "keyword": _read_keyword(keyword),
    }
    filters = {name: value for name, value in filters.items() if value}

    found = table["rows"]
    for name, key_field, name_field in (("periods", "period_code", "period_name"), ("areas", "area_code", "area_name"),
                                        ("indicators", "indicator_id", "indicator_name")):
        if name in filters:
            wanted = set(filters[name])
            found = [row for row in found if row[key_field] in wanted or row[name_field] in wanted]
    if "keyword" in filters:
        text = filters["keyword"].casefold()
        found = [row for row in found if _has_keyword(row, text)]
    return filters, found


def preview_table(table, periods=None, areas=None, indicators=None, keyword=None, page=1, page_size=DEFAULT_PAGE_SIZE):
    """
    筛选并分页查看一张原表，返回新字典，不改动输入，value 原样保留。
    Filter and paginate one raw table and return a new dict. The input is not changed and value is kept verbatim.

    periods、areas、indicators 按代码或名称精确匹配，同一条件内任一命中即可；不同条件须同时满足。
    periods, areas and indicators match a code or a name exactly. Any match within one filter is enough, while
    different filters must all hold.

    筛选选项始终取自整表，便于改选。applied_filters 只含生效的条件，可直接作为参数再次传入。
    The choices always come from the full table so the user can change the selection. applied_filters contains only
    active filters and can be passed back as arguments.

    页码超出范围时返回空行和真实总页数；没有匹配行时总页数为 0。
    A page beyond the end returns no rows with the true page count; when nothing matches, the page count is 0.
    """
    _check_table(table)
    _check_integer("page", page)
    _check_integer("page_size", page_size, MAX_PAGE_SIZE)
    rows = table["rows"]
    filters, found = filter_rows(table, periods, areas, indicators, keyword)

    total_pages = (len(found) + page_size - 1) // page_size
    start = (page - 1) * page_size
    # 只复制当前页，避免大表整表复制 / copy only the current page, not the whole of a large table
    page_rows = [deepcopy(row) for row in found[start:start + page_size]]
    return {
        **{name: deepcopy(table[name]) for name in META_FIELDS},
        "available_periods": _list_choices(rows, "period_code", "period_name", "code"),
        "available_areas": _list_choices(rows, "area_code", "area_name", "code"),
        "available_indicators": _list_choices(rows, "indicator_id", "indicator_name", "id"),
        "total_rows": len(rows),
        "filtered_rows": len(found),
        "page_row_count": len(page_rows),
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "has_prev": page > 1 and total_pages > 0,
        "has_next": page < total_pages,
        "rows": page_rows,
        "applied_filters": filters,
    }


def _get_sort_key(option):
    """
    生成版本排序键：先比保存时间，再比版本号。无法识别的时间排在最后。
    Build the sort key of a version: the saved time first, then the version ID. An unreadable time sorts last.

    带时区的时间先换算为本机时间，才能与归档使用的无时区本机时间比较。
    A time with a zone is converted to local time first, so it can be compared with the zoneless local times used
    by the archive.
    """
    saved_at = option["saved_at"]
    moment = datetime.min
    if isinstance(saved_at, str):
        # Python 3.9 不认识结尾的 Z / Python 3.9 does not understand a trailing Z
        text = saved_at[:-1] + "+00:00" if saved_at.endswith("Z") else saved_at
        try:
            moment = datetime.fromisoformat(text)
            if moment.tzinfo is not None:
                moment = moment.astimezone().replace(tzinfo=None)
        except (ValueError, OverflowError):
            moment = datetime.min
    return moment, str(option["version_id"] or "")


def list_version_options(versions):
    """
    生成版本选择列表，最新的在前，返回副本，不改动输入。
    Build the entries of the version picker, newest first, as copies without changing the input.

    缺少的 saved_at、completeness 显示为 None，不猜测是否完整；没有 source_summary 时使用 source。
    A missing saved_at or completeness becomes None, and completeness is never guessed. Without source_summary, source
    is used instead.
    """
    if not isinstance(versions, (list, tuple)):
        raise PreviewValidationError("versions", "wrong_type", "必须是列表 / must be a list")
    options = []
    for number, version in enumerate(versions):
        if not isinstance(version, dict):
            raise PreviewValidationError(f"versions[{number}]", "wrong_type", "必须是字典 / must be a dict")
        if "version_id" not in version:
            raise PreviewValidationError(f"versions[{number}].version_id", "missing",
                                         "版本缺少此字段 / the version lacks this field")
        options.append({
            "version_id": version["version_id"],
            "saved_at": version.get("saved_at"),
            "completeness": deepcopy(version.get("completeness")),
            "source_summary": deepcopy(version.get("source_summary", version.get("source"))),
        })
    return sorted(options, key=_get_sort_key, reverse=True)

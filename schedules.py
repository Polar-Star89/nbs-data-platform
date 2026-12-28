"""
定时计划、重叠保护、目录变化与数值修订比较（A16 核心，不联网、不读写原始数据）
Schedules, overlap guard, catalog and revision diffs (A16 core, no network, never touches raw data)
"""
import calendar
import copy
import datetime as dt
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

try:
    import zoneinfo
except ImportError:  # Python 3.8 及以前 / Python 3.8 and older
    zoneinfo = None

FILE_VERSION = 1
FREQUENCIES = ("weekly", "monthly")
MODES = ("fill", "refresh")
DEFAULT_TIMEZONE = "Asia/Shanghai"

# 系统没有时区库时的后备，只收没有夏令时的 / Fallback without tz data, only zones without DST
FALLBACK_OFFSETS = {"Asia/Shanghai": 8, "Asia/Hong_Kong": 8, "Asia/Singapore": 8, "Asia/Tokyo": 9}

# 改了这些才重排下次时间 / Only changes to these move the next run
TIMING_FIELDS = ("frequency", "day_of_week", "day_of_month", "hour", "minute", "timezone", "enabled")
EDITABLE_FIELDS = ("name", "plan_id", "mode") + TIMING_FIELDS
TIME_FIELDS = ("last_run_at", "next_run_at", "created_at", "updated_at")
ALL_FIELDS = ("schedule_id", "requires_modal", "last_status", "last_error", "last_task_id") + EDITABLE_FIELDS + TIME_FIELDS

DUPLICATE_PLAN_ACTIVE = "DUPLICATE_PLAN_ACTIVE"
SCHEDULE_ALREADY_RUNNING = "SCHEDULE_ALREADY_RUNNING"

Schedule = Dict[str, Any]
TableKey = Tuple[str, str]
TimeLike = Union[dt.datetime, str]


# ---------- 错误 / Errors ----------

class ScheduleValidationError(ValueError):
    """
    参数不合法，带字段和稳定错误码
    Invalid input, with the field and a stable error code
    """

    def __init__(self, field: str, code: str, message: str):
        """
        记录字段、错误码和说明
        Keep the field, code and message
        """
        super().__init__(message)
        self.field = field
        self.code = code
        self.message = message

    def to_dict(self) -> Dict[str, str]:
        """
        转成接口可直接返回的字典
        Return a dict ready for an API response
        """
        return {"field": self.field, "code": self.code, "message": self.message}


class ScheduleNotFoundError(ScheduleValidationError):
    """
    计划编号不存在
    The schedule id does not exist
    """

    def __init__(self, schedule_id: Any):
        """
        记录找不到的编号
        Keep the id that was not found
        """
        super().__init__("schedule_id", "SCHEDULE_NOT_FOUND", f"计划不存在 / Schedule not found: {schedule_id}")


class ScheduleCorruptionError(RuntimeError):
    """
    计划文件损坏，不会自动清空或覆盖
    The schedule file is corrupt; it is never reset or overwritten automatically
    """

    def __init__(self, path: Path, reason: str):
        """
        记录文件位置和原因
        Keep the file path and the reason
        """
        super().__init__(f"计划文件损坏 / Corrupt schedule file: {path}: {reason}")
        self.field, self.code, self.message = "schedules_file", "SCHEDULES_CORRUPTED", str(self)
        self.path = path
        self.reason = reason


# ---------- 时间 / Time ----------

def resolve_timezone(name: Any) -> dt.tzinfo:
    """
    解析 IANA 名称或固定偏移（+08:00、UTC+8、UTC、Z）
    Resolve an IANA name or a fixed offset (+08:00, UTC+8, UTC, Z)
    """
    if isinstance(name, str):
        if name in ("UTC", "Z"):
            return dt.timezone.utc
        match = re.fullmatch(r"(?:UTC)?([+-])(\d{1,2})(?::?([0-5]\d))?", name)
        if match:
            sign, hours, minutes = match.groups()
            offset = dt.timedelta(hours=int(hours), minutes=int(minutes or 0))
            if offset <= dt.timedelta(hours=14):
                return dt.timezone(-offset if sign == "-" else offset)
        elif name:
            if zoneinfo is not None:
                try:
                    return zoneinfo.ZoneInfo(name)
                except (KeyError, ValueError, OSError):
                    pass  # 名称错误或缺时区库 / Bad name or no tz data
            if name in FALLBACK_OFFSETS:
                return dt.timezone(dt.timedelta(hours=FALLBACK_OFFSETS[name]))
    raise ScheduleValidationError("timezone", "INVALID_TIMEZONE", f"无法识别时区 / Unknown timezone: {name!r}")


def parse_time(value: TimeLike, field: str) -> dt.datetime:
    """
    读取带时区的时间；不带时区的会有歧义，直接拒绝
    Read an aware time; naive times are ambiguous and rejected
    """
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    if not isinstance(value, dt.datetime) or value.utcoffset() is None:
        raise ScheduleValidationError(
            field, "INVALID_DATETIME", f"需要带时区的时间 / A timezone-aware time is required: {value!r}")
    return value


def utc_now() -> dt.datetime:
    """
    当前 UTC 时间
    Current time in UTC
    """
    return dt.datetime.now(dt.timezone.utc)


def compute_next_run(schedule: Schedule, after: Optional[TimeLike] = None) -> dt.datetime:
    """
    返回严格晚于 after 的下一次时间（计划所在时区），不看 enabled
    Return the next time strictly later than after, in the schedule's timezone; enabled is ignored
    """
    rule = validate_rule(schedule)
    zone = resolve_timezone(rule["timezone"])
    after = (utc_now() if after is None else parse_time(after, "after")).astimezone(dt.timezone.utc)
    today = after.astimezone(zone).date()
    step = 0
    while True:
        if rule["frequency"] == "weekly":
            day = today + dt.timedelta(days=(rule["day_of_week"] - today.weekday()) % 7 + 7 * step)
        else:
            months = today.year * 12 + today.month - 1 + step
            year, month = months // 12, months % 12 + 1
            # 31 日在短月取月末 / Day 31 becomes the last day of a short month
            day = dt.date(year, month, min(rule["day_of_month"], calendar.monthrange(year, month)[1]))
        local = dt.datetime(day.year, day.month, day.day, rule["hour"], rule["minute"], tzinfo=zone)
        # 经 UTC 比较，夏令时跳过的时刻自动顺延 / Compare in UTC; times skipped by DST move forward
        moment = local.astimezone(dt.timezone.utc)
        if moment > after:
            return moment.astimezone(zone)
        step += 1


# ---------- 校验 / Validation ----------

def check_text(value: Any, field: str) -> str:
    """
    必须是非空文字，去掉首尾空格
    Must be non-empty text; surrounding spaces are removed
    """
    if not isinstance(value, str) or not value.strip():
        raise ScheduleValidationError(field, "REQUIRED", f"{field} 不能为空 / {field} is required")
    return value.strip()


def check_choice(value: Any, field: str, choices: Tuple[str, ...]) -> str:
    """
    必须是给定选项之一
    Must be one of the choices
    """
    if not isinstance(value, str) or value not in choices:
        raise ScheduleValidationError(
            field, "INVALID_CHOICE", f"{field} 只能是 / {field} must be one of: {', '.join(choices)}")
    return value


def check_int(value: Any, field: str, low: int, high: int) -> int:
    """
    必须是范围内的整数，True 和 False 不算
    Must be an integer in range; True and False do not count
    """
    if value is None:
        raise ScheduleValidationError(field, "REQUIRED", f"{field} 不能为空 / {field} is required")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScheduleValidationError(field, "INVALID_TYPE", f"{field} 必须是整数 / {field} must be an integer")
    if not low <= value <= high:
        raise ScheduleValidationError(
            field, "OUT_OF_RANGE", f"{field} 必须在 {low} 到 {high} 之间 / {field} must be from {low} to {high}")
    return value


def validate_rule(schedule: Schedule) -> Schedule:
    """
    校验时间规则；用不到的日期字段置空
    Validate the timing rule; the day field that is not used becomes None
    """
    frequency = check_choice(schedule.get("frequency"), "frequency", FREQUENCIES)
    weekly = frequency == "weekly"
    zone = schedule.get("timezone")
    resolve_timezone(zone)
    return {
        "frequency": frequency,
        "day_of_week": check_int(schedule.get("day_of_week"), "day_of_week", 0, 6) if weekly else None,
        "day_of_month": None if weekly else check_int(schedule.get("day_of_month"), "day_of_month", 1, 31),
        "hour": check_int(schedule.get("hour"), "hour", 0, 23),
        "minute": check_int(schedule.get("minute"), "minute", 0, 59),
        "timezone": zone,
    }


def validate_settings(schedule: Schedule) -> Schedule:
    """
    校验全部可编辑字段，返回整理后的新字典
    Validate every editable field and return a new clean dict
    """
    enabled = schedule.get("enabled")
    if not isinstance(enabled, bool):
        raise ScheduleValidationError("enabled", "INVALID_TYPE", "enabled 必须是布尔值 / enabled must be a boolean")
    return {
        "name": check_text(schedule.get("name"), "name"),
        "plan_id": check_text(schedule.get("plan_id"), "plan_id"),
        "mode": check_choice(schedule.get("mode"), "mode", MODES),
        "enabled": enabled,
        **validate_rule(schedule),
    }


# ---------- 计划存储 / Schedule store ----------

# 同一文件的多个实例共用一把锁 / Stores opened on the same file share one lock
_LOCKS: Dict[str, Any] = {}
_LOCKS_GUARD = threading.Lock()


class ScheduleStore:
    """
    周、月计划的保存与查询。线程安全；多个进程不能同时写同一文件
    Save and query weekly and monthly schedules. Thread-safe; only one process may write the file
    """

    def __init__(self, schedules_path: Union[str, Path], clock: Callable[[], dt.datetime] = utc_now):
        """
        打开计划文件，损坏时立即报错；clock 供测试替换
        Open the schedule file and fail at once if corrupt; clock can be replaced in tests
        """
        self.path = Path(schedules_path).resolve()
        self._clock = clock
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(str(self.path), threading.RLock())
        with self._lock:
            self._read()

    def create_schedule(self, name: str, plan_id: str, frequency: str, day_of_week: Optional[int] = None,
                        day_of_month: Optional[int] = None, hour: int = 0, minute: int = 0,
                        timezone: str = DEFAULT_TIMEZONE, mode: str = "refresh", enabled: bool = True) -> Schedule:
        """
        新建计划并算好下次时间。默认重新抓取整表，只补缺就拿不到新一期的数据
        Create a schedule and work out its next run. By default everything is fetched again, filling gaps never brings a new period
        """
        settings = validate_settings({
            "name": name, "plan_id": plan_id, "frequency": frequency, "day_of_week": day_of_week,
            "day_of_month": day_of_month, "hour": hour, "minute": minute, "timezone": timezone,
            "mode": mode, "enabled": enabled,
        })
        with self._lock:
            schedules = self._read()
            now = self._now()
            schedule = {
                "schedule_id": uuid.uuid4().hex,
                **settings,
                "requires_modal": False,  # 定时运行不等弹窗 / Scheduled runs never wait for a modal
                "last_run_at": None,
                "last_status": None,
                "last_error": "",
                "last_task_id": None,
                "next_run_at": self._next_text(settings, now),
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
            schedules.append(schedule)
            self._write(schedules)
            return copy.deepcopy(schedule)

    def get_schedule(self, schedule_id: str) -> Schedule:
        """
        按编号读取，不存在时报 ScheduleNotFoundError
        Read one by id; raise ScheduleNotFoundError if missing
        """
        with self._lock:
            return self._find(self._read(), schedule_id)

    def list_schedules(self) -> List[Schedule]:
        """
        按创建顺序列出全部计划
        List all schedules in creation order
        """
        with self._lock:
            return self._read()

    def update_schedule(self, schedule_id: str, **changes: Any) -> Schedule:
        """
        修改可编辑字段；时间规则或启停有变才重排下次时间
        Change editable fields; the next run moves only if the timing or enabled changes
        """
        for field in changes:
            if field not in EDITABLE_FIELDS:
                raise ScheduleValidationError(
                    field, "FIELD_NOT_EDITABLE", f"{field} 不能修改 / {field} cannot be changed")
        with self._lock:
            schedules = self._read()
            schedule = self._find(schedules, schedule_id)
            settings = validate_settings({**schedule, **changes})
            moved = any(settings[field] != schedule[field] for field in TIMING_FIELDS)
            schedule.update(settings)
            now = self._now()
            if moved:
                schedule["next_run_at"] = self._next_text(schedule, now)
            schedule["updated_at"] = now.isoformat()
            self._write(schedules)
            return copy.deepcopy(schedule)

    def delete_schedule(self, schedule_id: str) -> None:
        """
        只删除计划，不影响方案和原始数据
        Delete the schedule only; plans and raw data are untouched
        """
        with self._lock:
            schedules = self._read()
            schedules.remove(self._find(schedules, schedule_id))
            self._write(schedules)

    def get_due_schedules(self, now: Optional[TimeLike] = None) -> List[Schedule]:
        """
        已启用且到期的计划，早的在前；停机错过多次也只补一次
        Enabled schedules that are due, earliest first; several missed runs are caught up only once
        """
        moment = self._now() if now is None else parse_time(now, "now")
        due = [s for s in self.list_schedules()
               if s["enabled"] and parse_time(s["next_run_at"], "next_run_at") <= moment]
        return sorted(due, key=lambda s: parse_time(s["next_run_at"], "next_run_at"))

    def compute_next_run(self, schedule: Schedule, after: Optional[TimeLike] = None) -> dt.datetime:
        """
        同模块函数 compute_next_run，默认从现在算起
        Same as the module function compute_next_run, from now by default
        """
        return compute_next_run(schedule, self._now() if after is None else after)

    def record_run_result(self, schedule_id: str, status: str, task_id: Optional[str] = None, error: Any = "",
                          run_at: Optional[TimeLike] = None) -> Schedule:
        """
        记录最近一次结果并排下次；run_at 是开始时间，同一次运行多次记录要传同一个值
        Record the latest result and plan the next run; run_at is the start time, reuse it for the same run
        """
        status = check_text(status, "status")
        if task_id is not None:
            task_id = check_text(task_id, "task_id")
        with self._lock:
            schedules = self._read()
            schedule = self._find(schedules, schedule_id)
            now = self._now()
            started = now if run_at is None else parse_time(run_at, "run_at")
            schedule.update({
                "last_run_at": started.isoformat(),
                "last_status": status,
                "last_error": "" if error is None else str(error),
                "last_task_id": task_id,
                "updated_at": now.isoformat(),
            })
            # 没到点的提前运行不占用下次 / An early run does not use up the next slot
            if schedule["enabled"] and parse_time(schedule["next_run_at"], "next_run_at") <= started:
                schedule["next_run_at"] = self._next_text(schedule, started)
            self._write(schedules)
            return copy.deepcopy(schedule)

    def _now(self) -> dt.datetime:
        """
        当前 UTC 时间
        Current time in UTC
        """
        return parse_time(self._clock(), "clock").astimezone(dt.timezone.utc)

    @staticmethod
    def _next_text(schedule: Schedule, after: dt.datetime) -> Optional[str]:
        """
        下次时间的文字，停用时为空
        The next run as text, None when disabled
        """
        return compute_next_run(schedule, after).isoformat() if schedule["enabled"] else None

    @staticmethod
    def _find(schedules: List[Schedule], schedule_id: str) -> Schedule:
        """
        在列表里找一个计划
        Find one schedule in the list
        """
        for schedule in schedules:
            if schedule["schedule_id"] == schedule_id:
                return schedule
        raise ScheduleNotFoundError(schedule_id)

    def _read(self) -> List[Schedule]:
        """
        每次从文件读取并校验，文件不存在算空
        Read and check the file every time; a missing file means no schedules
        """
        try:
            data = json.loads(self.path.read_bytes().decode("utf-8"))
        except FileNotFoundError:
            return []
        except ValueError as error:
            raise ScheduleCorruptionError(self.path, f"不是有效 JSON / not valid JSON: {error}") from error
        if not isinstance(data, dict) or data.get("version") != FILE_VERSION or not isinstance(data.get("schedules"), list):
            raise ScheduleCorruptionError(self.path, "结构或版本不符 / unexpected structure or version")
        seen = set()
        for number, schedule in enumerate(data["schedules"]):
            try:
                self._check_saved(schedule)
            except ValueError as error:
                raise ScheduleCorruptionError(self.path, f"第 {number + 1} 条 / entry {number + 1}: {error}") from error
            if schedule["schedule_id"] in seen:
                raise ScheduleCorruptionError(self.path, f"编号重复 / duplicate id: {schedule['schedule_id']}")
            seen.add(schedule["schedule_id"])
        return data["schedules"]

    @staticmethod
    def _check_saved(schedule: Any) -> None:
        """
        检查一条已保存的计划
        Check one saved schedule
        """
        if not isinstance(schedule, dict):
            raise ValueError("不是对象 / not an object")
        missing = [field for field in ALL_FIELDS if field not in schedule]
        if missing:
            raise ValueError(f"缺少字段 / missing fields: {', '.join(missing)}")
        check_text(schedule["schedule_id"], "schedule_id")
        validate_settings(schedule)
        if schedule["requires_modal"] is not False:
            raise ValueError("requires_modal 必须为 false / requires_modal must be false")
        for field in TIME_FIELDS:
            # 没跑过没有上次，停用没有下次 / No last run before the first one, no next run when disabled
            optional = field == "last_run_at" or (field == "next_run_at" and not schedule["enabled"])
            if not (optional and schedule[field] is None):
                parse_time(schedule[field], field)

    def _write(self, schedules: List[Schedule]) -> None:
        """
        先写临时文件并落盘再替换，中途失败旧文件不变
        Write and sync a temp file, then replace; a failure leaves the old file as it was
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f"{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump({"version": FILE_VERSION, "schedules": schedules}, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, self.path)
        finally:
            if temp.exists():
                temp.unlink()


# ---------- 重叠保护 / Overlap guard ----------

def table_key(item: Any) -> TableKey:
    """
    取出 (db_id, table_id)，可传字典或二元组
    Get (db_id, table_id) from a dict or a pair
    """
    if isinstance(item, dict):
        key = (item.get("db_id"), item.get("table_id"))
    elif isinstance(item, (tuple, list)) and len(item) == 2:
        key = tuple(item)
    else:
        key = (None, None)
    if not all(isinstance(part, str) and part for part in key):
        raise ValueError(f"需要 db_id 和 table_id / db_id and table_id are required: {item!r}")
    return key


class RunOverlapGuard:
    """
    手动与定时共用的重叠保护，只在本进程内存中，重启后自动清空
    Overlap guard shared by manual and scheduled runs; held in this process only, empty after a restart
    """

    def __init__(self):
        """
        从没有运行开始
        Start with no active runs
        """
        self._lock = threading.RLock()
        self._active: Dict[str, Dict[str, Any]] = {}

    def try_acquire(self, plan_id: Optional[str], tables: Iterable[Any] = (), schedule_id: Optional[str] = None,
                    run_id: Optional[str] = None) -> Dict[str, Any]:
        """
        尝试登记一次运行。同计划、同方案或整表清单相同则拒绝；仅部分重叠时放行并列出重叠表
        Try to register a run. Same schedule, plan or table set is refused; a partial overlap is allowed and listed
        """
        keys = frozenset(table_key(t) for t in tables)
        if plan_id is None and not keys:
            raise ValueError("需要 plan_id 或 tables / plan_id or tables is required")
        with self._lock:
            run_id = run_id or uuid.uuid4().hex
            if run_id in self._active:
                raise ValueError(f"运行编号已在使用 / run_id is already active: {run_id}")
            runs = list(self._active.values())
            for run in runs:
                if schedule_id is not None and run["schedule_id"] == schedule_id:
                    return self._refuse(SCHEDULE_ALREADY_RUNNING, "该计划正在运行 / This schedule is already running", run)
            for run in runs:
                if (plan_id is not None and run["plan_id"] == plan_id) or (keys and run["tables"] == keys):
                    return self._refuse(
                        DUPLICATE_PLAN_ACTIVE, "相同方案或表清单正在运行 / The same plan or table set is already running", run)
            overlap = sorted({key for run in runs for key in run["tables"] & keys})
            self._active[run_id] = {
                "run_id": run_id, "plan_id": plan_id, "schedule_id": schedule_id,
                "trigger": "manual" if schedule_id is None else "scheduled", "tables": keys,
            }
            return {"allowed": True, "run_id": run_id, "code": None, "message": "",
                    "active_run": None, "overlapping_tables": overlap}

    def release(self, run_id: str) -> bool:
        """
        完成、失败或停止后释放，请放在 finally；重复释放返回 False
        Release after success, failure or stop, best in finally; releasing twice returns False
        """
        with self._lock:
            return self._active.pop(run_id, None) is not None

    def active_runs(self) -> List[Dict[str, Any]]:
        """
        列出正在运行的登记
        List the active runs
        """
        with self._lock:
            return [self._view(run) for run in self._active.values()]

    @staticmethod
    def _view(run: Dict[str, Any]) -> Dict[str, Any]:
        """
        可对外返回的副本
        A copy that is safe to return
        """
        return {**run, "tables": sorted(run["tables"])}

    def _refuse(self, code: str, message: str, run: Dict[str, Any]) -> Dict[str, Any]:
        """
        拒绝结果，附上占用它的运行
        A refusal with the run that blocks it
        """
        return {"allowed": False, "run_id": None, "code": code, "message": f"{message}: {run['run_id']}",
                "active_run": self._view(run), "overlapping_tables": []}


# ---------- 目录变化 / Catalog changes ----------

def group_tables(tables: Iterable[Any]) -> Dict[TableKey, Dict[str, Any]]:
    """
    按表合并；同一张表可以挂在多个路径下
    Group by table; one table may be listed under several paths
    """
    found: Dict[TableKey, Dict[str, Any]] = {}
    for item in tables:
        entry = found.setdefault(table_key(item), {"name": None, "paths": []})
        if isinstance(item, dict):
            if entry["name"] is None:
                entry["name"] = item.get("name")
            path = item.get("path")
            if path is not None and path not in entry["paths"]:
                entry["paths"].append(path)
    return found


def analyze_catalog_impact(old_tables: Iterable[Any], new_tables: Iterable[Any],
                           plan_tables: Iterable[Any]) -> Dict[str, List[Dict[str, Any]]]:
    """
    比较两份目录并标出受影响的方案表，不改输入。只应传入两次都完整读取的库，否则没读到会被当成下线
    Compare two catalogs and flag affected plan tables; inputs are unchanged. Pass only databases fully read
    both times, otherwise unread tables look removed
    """
    old, new, plan = group_tables(old_tables), group_tables(new_tables), group_tables(plan_tables)

    def describe(key: TableKey, entry: Dict[str, Any]) -> Dict[str, Any]:
        """
        一张表的说明
        Describe one table
        """
        return {"db_id": key[0], "table_id": key[1], "name": entry["name"],
                "path": entry["paths"][0] if entry["paths"] else None, "paths": list(entry["paths"])}

    def change(key: TableKey) -> Dict[str, Any]:
        """
        一张表的前后名称和路径
        Names and paths of one table, before and after
        """
        before, after = describe(key, old[key]), describe(key, new[key])
        return {"db_id": key[0], "table_id": key[1],
                **{f"{side}_{field}": entry[field] for field in ("name", "path", "paths")
                   for side, entry in (("old", before), ("new", after))}}

    both = sorted(old.keys() & new.keys())
    # 缺名称或路径就无法判断，不报变化 / Without a name or path on both sides nothing can be said
    renamed = [k for k in both if None not in (old[k]["name"], new[k]["name"]) and old[k]["name"] != new[k]["name"]]
    moved = [k for k in both if old[k]["paths"] and new[k]["paths"] and set(old[k]["paths"]) != set(new[k]["paths"])]
    removed = sorted(old.keys() - new.keys())

    impacted = []
    for key in sorted(plan):
        kinds = [kind for kind, keys in (("removed", removed), ("renamed", renamed), ("path_changed", moved))
                 if key in keys]
        if key not in old and key not in new:
            kinds = ["not_in_catalog"]  # 更早就下线或编号有误 / Removed earlier, or a wrong id
        if kinds:
            impacted.append({
                "db_id": key[0], "table_id": key[1], "changes": kinds,
                "old": describe(key, old[key]) if key in old else None,
                "new": describe(key, new[key]) if key in new else None,
            })
    return {
        "added": [describe(k, new[k]) for k in sorted(new.keys() - old.keys())],
        "removed": [describe(k, old[k]) for k in removed],
        "renamed": [change(k) for k in renamed],
        "path_changed": [change(k) for k in moved],
        "impacted_plan_tables": impacted,
    }


# ---------- 数值修订 / Value revisions ----------

RECORD_KEY = ("indicator_id", "area_code", "period_code")


def index_records(records: Iterable[Dict[str, Any]]) -> Dict[Tuple[Any, ...], Any]:
    """
    按键取值；同一键出现不同值时报错，不悄悄丢数据
    Map keys to values; conflicting values for one key raise instead of being lost
    """
    values: Dict[Tuple[Any, ...], Any] = {}
    for record in records:
        missing = [field for field in RECORD_KEY + ("value",) if field not in record]
        if missing:
            raise ValueError(f"记录缺少字段 / record is missing: {', '.join(missing)}")
        key = tuple(record[field] for field in RECORD_KEY)
        if key in values and not same_value(values[key], record["value"]):
            raise ValueError(f"同一键有不同值 / conflicting values for one key: {key}")
        values[key] = record["value"]
    return values


def same_value(a: Any, b: Any) -> bool:
    """
    按原样比较，"1.0" 和 "1" 不同；两个 NaN 算相同
    Compare as saved, "1.0" differs from "1"; two NaN count as the same
    """
    return a == b or (a != a and b != b)


def diff_revision_values(old_records: Iterable[Dict[str, Any]],
                         new_records: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """
    比较同一张表的两个版本，列出新增、消失和改值，不改输入
    Compare two versions of one table: added, removed and revised cells; inputs are unchanged
    """
    old, new = index_records(old_records), index_records(new_records)

    def cells(keys: Iterable[Tuple[Any, ...]], values: Callable[[Tuple[Any, ...]], Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        按键排序后逐格输出
        One entry per cell, sorted by key
        """
        return [{**dict(zip(RECORD_KEY, key)), **values(key)} for key in sorted(keys, key=lambda k: tuple(map(str, k)))]

    both = old.keys() & new.keys()
    revised = [key for key in both if not same_value(old[key], new[key])]
    result: Dict[str, Any] = {
        "added_cells": cells(new.keys() - old.keys(), lambda k: {"value": new[k]}),
        "removed_cells": cells(old.keys() - new.keys(), lambda k: {"value": old[k]}),
        "revised_cells": cells(revised, lambda k: {"old_value": old[k], "new_value": new[k]}),
    }
    result["summary"] = {
        "added": len(result["added_cells"]), "removed": len(result["removed_cells"]),
        "revised": len(revised), "unchanged": len(both) - len(revised),
    }
    return result

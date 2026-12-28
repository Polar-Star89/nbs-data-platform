"""A15 系统设置核心模块 / A15 System Settings Core Module.

提供纯标准库的系统设置模型、严格参数校验、原子持久化与操作快照隔离。
Provides a stdlib-only settings model, strict validation, atomic persistence,
and immutable/deep-copied operation snapshots.
"""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Tuple, Union

# ---------------------------------------------------------------------------
# 常量与默认配置 / Constants and default values
# ---------------------------------------------------------------------------

ALLOWED_LANGUAGES: Tuple[str, ...] = ("zh", "en")
ALLOWED_MODES: Tuple[str, ...] = ("fill", "refresh")
ALLOWED_LOG_LEVELS: Tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")

# 约定每次请求至少等 2 秒，设置里也不能更短 / we agreed on at least 2 seconds, nobody can choose less
MIN_REQUEST_INTERVAL_SECONDS: float = 2.0
MAX_REQUEST_INTERVAL_SECONDS: float = 600.0
MAX_RETRY_LIMIT: int = 10

DEFAULT_LANGUAGE: str = "zh"
DEFAULT_MODE: str = "fill"
DEFAULT_STORAGE_DIR: str = "data"
DEFAULT_REQUEST_INTERVAL_MIN: float = 2.0
DEFAULT_REQUEST_INTERVAL_MAX: float = 5.0
DEFAULT_MAX_RETRIES: int = 3
DEFAULT_RETRY_BACKOFF_SECONDS: Tuple[Union[int, float], ...] = (10, 30, 60)
DEFAULT_LOG_LEVEL: str = "INFO"
DEFAULT_LOG_TO_FILE: bool = True
DEFAULT_STOP_ON_ACCESS_LIMIT: bool = True
DEFAULT_SETTINGS_FILENAME: str = "settings.json"

# 稳定错误码 / Stable validation & persistence error codes
ERROR_INVALID_LANGUAGE: str = "INVALID_LANGUAGE"
ERROR_INVALID_MODE: str = "INVALID_MODE"
ERROR_INVALID_STORAGE_DIR: str = "INVALID_STORAGE_DIR"
ERROR_INVALID_INTERVAL: str = "INVALID_INTERVAL"
ERROR_INVALID_MAX_RETRIES: str = "INVALID_MAX_RETRIES"
ERROR_INVALID_RETRY_BACKOFF: str = "INVALID_RETRY_BACKOFF"
ERROR_INVALID_LOG_LEVEL: str = "INVALID_LOG_LEVEL"
ERROR_INVALID_LOG_TO_FILE: str = "INVALID_LOG_TO_FILE"
ERROR_IMMUTABLE_SAFETY_RULE: str = "IMMUTABLE_SAFETY_RULE"
ERROR_UNKNOWN_FIELD: str = "UNKNOWN_FIELD"
ERROR_MISSING_FIELD: str = "MISSING_FIELD"
ERROR_INVALID_SETTINGS_PAYLOAD: str = "INVALID_SETTINGS_PAYLOAD"
ERROR_CORRUPT_SETTINGS: str = "CORRUPT_SETTINGS"

KNOWN_FIELDS: Tuple[str, ...] = (
    "language",
    "default_mode",
    "storage_dir",
    "request_interval_min",
    "request_interval_max",
    "max_retries",
    "retry_backoff_seconds",
    "log_level",
    "log_to_file",
    "stop_on_access_limit",
)

__all__ = [
    "ALLOWED_LANGUAGES",
    "ALLOWED_MODES",
    "ALLOWED_LOG_LEVELS",
    "MIN_REQUEST_INTERVAL_SECONDS",
    "MAX_RETRY_LIMIT",
    "DEFAULT_LANGUAGE",
    "DEFAULT_MODE",
    "DEFAULT_STORAGE_DIR",
    "DEFAULT_REQUEST_INTERVAL_MIN",
    "DEFAULT_REQUEST_INTERVAL_MAX",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_BACKOFF_SECONDS",
    "DEFAULT_LOG_LEVEL",
    "DEFAULT_LOG_TO_FILE",
    "DEFAULT_STOP_ON_ACCESS_LIMIT",
    "DEFAULT_SETTINGS_FILENAME",
    "ERROR_INVALID_LANGUAGE",
    "ERROR_INVALID_MODE",
    "ERROR_INVALID_STORAGE_DIR",
    "ERROR_INVALID_INTERVAL",
    "ERROR_INVALID_MAX_RETRIES",
    "ERROR_INVALID_RETRY_BACKOFF",
    "ERROR_INVALID_LOG_LEVEL",
    "ERROR_INVALID_LOG_TO_FILE",
    "ERROR_IMMUTABLE_SAFETY_RULE",
    "ERROR_UNKNOWN_FIELD",
    "ERROR_MISSING_FIELD",
    "ERROR_INVALID_SETTINGS_PAYLOAD",
    "ERROR_CORRUPT_SETTINGS",
    "KNOWN_FIELDS",
    "SettingsValidationError",
    "SettingsCorruptionError",
    "SystemSettings",
    "SettingsStore",
    "default_settings",
    "validate_settings_dict",
    "requires_explicit_confirmation",
]


# ---------------------------------------------------------------------------
# 异常定义 / Exception definitions
# ---------------------------------------------------------------------------


class SettingsValidationError(ValueError):
    """设置校验异常，携带字段名与稳定错误码 / Settings validation error with field and stable code."""

    def __init__(self, field: str, code: str, message: str) -> None:
        """初始化校验异常 / Initialize a validation error."""
        self.field = field
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {field}: {message}")

    def to_dict(self) -> Dict[str, str]:
        """导出为可序列化的错误字典 / Export as a JSON-serializable error dictionary."""
        return {
            "field": self.field,
            "code": self.code,
            "message": self.message,
        }


class SettingsCorruptionError(ValueError):
    """设置文件损坏异常 / Raised when the persisted settings file is corrupt or unreadable JSON."""

    def __init__(
        self,
        path: Union[str, Path],
        message: str,
        code: str = ERROR_CORRUPT_SETTINGS,
        field: str = "settings_file",
    ) -> None:
        """初始化文件损坏异常 / Initialize a settings corruption error."""
        self.path = str(path)
        self.code = code
        self.field = field
        self.message = message
        super().__init__(f"[{code}] {self.path}: {message}")

    def to_dict(self) -> Dict[str, str]:
        """导出为可序列化的错误字典 / Export as a JSON-serializable error dictionary."""
        return {
            "field": self.field,
            "code": self.code,
            "path": self.path,
            "message": self.message,
        }


# ---------------------------------------------------------------------------
# 数据模型 / Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SystemSettings:
    """系统设置不可变数据模型 / Immutable system settings data model."""

    language: str = DEFAULT_LANGUAGE
    default_mode: str = DEFAULT_MODE
    storage_dir: str = DEFAULT_STORAGE_DIR
    request_interval_min: float = DEFAULT_REQUEST_INTERVAL_MIN
    request_interval_max: float = DEFAULT_REQUEST_INTERVAL_MAX
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_backoff_seconds: List[Union[int, float]] = field(
        default_factory=lambda: list(DEFAULT_RETRY_BACKOFF_SECONDS)
    )
    log_level: str = DEFAULT_LOG_LEVEL
    log_to_file: bool = DEFAULT_LOG_TO_FILE
    stop_on_access_limit: bool = DEFAULT_STOP_ON_ACCESS_LIMIT

    def to_dict(self) -> Dict[str, Any]:
        """转换为深拷贝字典以便 JSON 序列化 / Convert to a deep-copied dict for JSON serialization."""
        return {
            "language": self.language,
            "default_mode": self.default_mode,
            "storage_dir": self.storage_dir,
            "request_interval_min": self.request_interval_min,
            "request_interval_max": self.request_interval_max,
            "max_retries": self.max_retries,
            "retry_backoff_seconds": copy.deepcopy(list(self.retry_backoff_seconds)),
            "log_level": self.log_level,
            "log_to_file": self.log_to_file,
            "stop_on_access_limit": self.stop_on_access_limit,
        }

    def snapshot(self) -> "SystemSettings":
        """返回深拷贝快照以隔离后续修改 / Return a deep-copied snapshot isolated from future updates."""
        return copy.deepcopy(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SystemSettings":
        """从字典构建并校验设置对象 / Build and validate a SystemSettings object from a mapping."""
        if not isinstance(data, Mapping):
            raise SettingsValidationError(
                field="settings",
                code=ERROR_INVALID_SETTINGS_PAYLOAD,
                message="设置内容必须是字典 / Settings payload must be a mapping.",
            )
        merged = default_settings().to_dict()
        for key in data.keys():
            if not isinstance(key, str) or key not in KNOWN_FIELDS:
                raise SettingsValidationError(
                    field=str(key),
                    code=ERROR_UNKNOWN_FIELD,
                    message=f"未知设置项 {key!r} / Unknown setting field {key!r}.",
                )
        merged.update(copy.deepcopy(dict(data)))
        return validate_settings_dict(merged)


def default_settings() -> SystemSettings:
    """返回默认系统设置副本 / Return a fresh SystemSettings instance with default values."""
    return SystemSettings()


# ---------------------------------------------------------------------------
# 校验辅助函数 / Validation helpers
# ---------------------------------------------------------------------------


def _is_finite_real_number(value: Any) -> bool:
    """判断是否为有限实数且非布尔值 / Return True if value is a finite int/float and not a bool."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:       # 大到不能变成小数的整数 / an integer that is too big for a float
        return False


def _validate_language(value: Any) -> str:
    """校验界面语言 / Validate UI language."""
    if not isinstance(value, str) or value not in ALLOWED_LANGUAGES:
        raise SettingsValidationError(
            field="language",
            code=ERROR_INVALID_LANGUAGE,
            message=(
                f"语言必须是 {ALLOWED_LANGUAGES} 之一 / "
                f"Language must be one of {ALLOWED_LANGUAGES}."
            ),
        )
    return value


def _validate_mode(value: Any, *, field_name: str = "default_mode") -> str:
    """校验运行模式 / Validate execution mode."""
    if not isinstance(value, str) or value not in ALLOWED_MODES:
        raise SettingsValidationError(
            field=field_name,
            code=ERROR_INVALID_MODE,
            message=(
                f"模式必须是 {ALLOWED_MODES} 之一 / "
                f"Mode must be one of {ALLOWED_MODES}."
            ),
        )
    return value


def _validate_storage_dir(value: Any) -> str:
    """校验存储目录（仅检查路径合法性，不创建、移动或删除文件）/ Validate storage dir path without modifying files."""
    if not isinstance(value, (str, Path)):
        raise SettingsValidationError(
            field="storage_dir",
            code=ERROR_INVALID_STORAGE_DIR,
            message="存储目录必须是字符串或路径 / Storage directory must be a string or Path.",
        )

    raw = str(value)
    if "\x00" in raw:
        raise SettingsValidationError(
            field="storage_dir",
            code=ERROR_INVALID_STORAGE_DIR,
            message="存储目录不能包含空字节 / Storage directory must not contain null bytes.",
        )

    stripped = raw.strip()
    if not stripped:
        raise SettingsValidationError(
            field="storage_dir",
            code=ERROR_INVALID_STORAGE_DIR,
            message="存储目录不能为空 / Storage directory must not be empty.",
        )

    try:
        expanded = Path(stripped).expanduser()
        resolved = expanded.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise SettingsValidationError(
            field="storage_dir",
            code=ERROR_INVALID_STORAGE_DIR,
            message=f"存储目录路径不可解析：{exc} / Storage directory path is not resolvable: {exc}",
        ) from exc

    # 若路径已存在（含悬空符号链接）且不是目录，则拒绝 / Reject existing files or non-directory targets (incl. broken symlinks).
    if (resolved.exists() and not resolved.is_dir()) or (
        os.path.lexists(str(expanded)) and not expanded.is_dir()
    ):
        raise SettingsValidationError(
            field="storage_dir",
            code=ERROR_INVALID_STORAGE_DIR,
            message="存储目录不能指向已存在的普通文件 / Storage directory must not point to an existing file.",
        )

    return stripped


def _validate_intervals(min_value: Any, max_value: Any) -> Tuple[float, float]:
    """校验请求间隔上下限 / Validate minimum and maximum request interval seconds."""
    if not _is_finite_real_number(min_value):
        raise SettingsValidationError(
            field="request_interval_min",
            code=ERROR_INVALID_INTERVAL,
            message="最小请求间隔必须是有限数字且非布尔值 / Minimum interval must be a finite non-boolean number.",
        )
    if not _is_finite_real_number(max_value):
        raise SettingsValidationError(
            field="request_interval_max",
            code=ERROR_INVALID_INTERVAL,
            message="最大请求间隔必须是有限数字且非布尔值 / Maximum interval must be a finite non-boolean number.",
        )

    interval_min = float(min_value)
    interval_max = float(max_value)

    if interval_min <= 0 or interval_min < MIN_REQUEST_INTERVAL_SECONDS:
        raise SettingsValidationError(
            field="request_interval_min",
            code=ERROR_INVALID_INTERVAL,
            message=(
                f"最小请求间隔必须 >= {MIN_REQUEST_INTERVAL_SECONDS} 秒 / "
                f"Minimum interval must be >= {MIN_REQUEST_INTERVAL_SECONDS} seconds."
            ),
        )
    if interval_max <= 0 or interval_max > MAX_REQUEST_INTERVAL_SECONDS:
        raise SettingsValidationError(
            field="request_interval_max",
            code=ERROR_INVALID_INTERVAL,
            message=(
                f"最大请求间隔必须大于 0，且不超过 {MAX_REQUEST_INTERVAL_SECONDS} 秒 / "
                f"Maximum interval must be > 0 and <= {MAX_REQUEST_INTERVAL_SECONDS} seconds."
            ),
        )
    if interval_min > interval_max:
        raise SettingsValidationError(
            field="request_interval_min",
            code=ERROR_INVALID_INTERVAL,
            message="最小请求间隔不能大于最大请求间隔 / Minimum interval must not exceed maximum interval.",
        )

    return interval_min, interval_max


def _validate_max_retries(value: Any) -> int:
    """校验最大重试次数 / Validate maximum retry attempts."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsValidationError(
            field="max_retries",
            code=ERROR_INVALID_MAX_RETRIES,
            message="最大重试次数必须是整数且非布尔值 / max_retries must be a non-boolean integer.",
        )
    if value < 0 or value > MAX_RETRY_LIMIT:
        raise SettingsValidationError(
            field="max_retries",
            code=ERROR_INVALID_MAX_RETRIES,
            message=(
                f"最大重试次数必须在 0 到 {MAX_RETRY_LIMIT} 之间 / "
                f"max_retries must be between 0 and {MAX_RETRY_LIMIT}."
            ),
        )
    return value


def _validate_retry_backoff(value: Any, max_retries: int) -> List[Union[int, float]]:
    """校验重试退避秒数列表 / Validate retry backoff seconds list."""
    if not isinstance(value, (list, tuple)):
        raise SettingsValidationError(
            field="retry_backoff_seconds",
            code=ERROR_INVALID_RETRY_BACKOFF,
            message="重试退避必须是数字列表 / retry_backoff_seconds must be a list or tuple of numbers.",
        )
    if max_retries > 0 and len(value) == 0:
        raise SettingsValidationError(
            field="retry_backoff_seconds",
            code=ERROR_INVALID_RETRY_BACKOFF,
            message="启用重试时退避列表不能为空 / retry_backoff_seconds must be non-empty when max_retries > 0.",
        )

    normalized: List[Union[int, float]] = []
    for item in value:
        if not _is_finite_real_number(item) or float(item) <= 0:
            raise SettingsValidationError(
                field="retry_backoff_seconds",
                code=ERROR_INVALID_RETRY_BACKOFF,
                message="退避时间元素必须是正的有限数字 / Every backoff value must be a positive finite number.",
            )
        # 保留整数类型以便与默认值 [10, 30, 60] 一致 / Preserve int vs float to match default [10, 30, 60].
        normalized.append(item if isinstance(item, int) else float(item))

    return normalized


def _validate_log_level(value: Any) -> str:
    """校验日志级别 / Validate logging level."""
    if not isinstance(value, str) or value not in ALLOWED_LOG_LEVELS:
        raise SettingsValidationError(
            field="log_level",
            code=ERROR_INVALID_LOG_LEVEL,
            message=(
                f"日志级别必须是 {ALLOWED_LOG_LEVELS} 之一 / "
                f"Log level must be one of {ALLOWED_LOG_LEVELS}."
            ),
        )
    return value


def _validate_log_to_file(value: Any) -> bool:
    """校验是否写入日志文件 / Validate log_to_file boolean flag."""
    if not isinstance(value, bool):
        raise SettingsValidationError(
            field="log_to_file",
            code=ERROR_INVALID_LOG_TO_FILE,
            message="log_to_file 必须是布尔值 / log_to_file must be a boolean.",
        )
    return value


def _validate_stop_on_access_limit(value: Any) -> bool:
    """校验不可关闭的限流保护开关 / Enforce the immutable stop_on_access_limit safety guardrail."""
    if value is not True:
        raise SettingsValidationError(
            field="stop_on_access_limit",
            code=ERROR_IMMUTABLE_SAFETY_RULE,
            message=(
                "安全保护规则不可关闭：stop_on_access_limit 必须保持为 True / "
                "Immutable safety rule: stop_on_access_limit must remain True."
            ),
        )
    return True


def validate_settings_dict(data: Mapping[str, Any]) -> SystemSettings:
    """完整校验设置字典并返回 SystemSettings / Strictly validate a full settings mapping."""
    if not isinstance(data, Mapping):
        raise SettingsValidationError(
            field="settings",
            code=ERROR_INVALID_SETTINGS_PAYLOAD,
            message="设置内容必须是字典 / Settings payload must be a mapping.",
        )

    for key in data.keys():
        if not isinstance(key, str) or key not in KNOWN_FIELDS:
            raise SettingsValidationError(
                field=str(key),
                code=ERROR_UNKNOWN_FIELD,
                message=f"未知设置项 {key!r} / Unknown setting field {key!r}.",
            )

    for field_name in KNOWN_FIELDS:
        if field_name not in data:
            raise SettingsValidationError(
                field=field_name,
                code=ERROR_MISSING_FIELD,
                message=f"缺少必要设置项 {field_name!r} / Missing required setting field {field_name!r}.",
            )

    language = _validate_language(data["language"])
    default_mode = _validate_mode(data["default_mode"], field_name="default_mode")
    storage_dir = _validate_storage_dir(data["storage_dir"])
    interval_min, interval_max = _validate_intervals(
        data["request_interval_min"],
        data["request_interval_max"],
    )
    max_retries = _validate_max_retries(data["max_retries"])
    retry_backoff = _validate_retry_backoff(data["retry_backoff_seconds"], max_retries)
    log_level = _validate_log_level(data["log_level"])
    log_to_file = _validate_log_to_file(data["log_to_file"])
    stop_on_access_limit = _validate_stop_on_access_limit(data["stop_on_access_limit"])

    return SystemSettings(
        language=language,
        default_mode=default_mode,
        storage_dir=storage_dir,
        request_interval_min=interval_min,
        request_interval_max=interval_max,
        max_retries=max_retries,
        retry_backoff_seconds=retry_backoff,
        log_level=log_level,
        log_to_file=log_to_file,
        stop_on_access_limit=stop_on_access_limit,
    )


def requires_explicit_confirmation(mode: str) -> bool:
    """判断指定模式是否需要用户显式确认 / Return True if mode requires explicit user confirmation.

    即使 default_mode 已设为 "refresh"，刷新模式仍必须显式确认。
    Even when default_mode is set to "refresh", refresh mode always requires explicit confirmation.
    """
    validated_mode = _validate_mode(mode, field_name="mode")
    return validated_mode == "refresh"


# ---------------------------------------------------------------------------
# 原子持久化存储 / Atomic persistence store
# ---------------------------------------------------------------------------


# 每次请求都会新建一个 SettingsStore，所以锁要共用，否则同时保存会互相覆盖
# Every request makes a new SettingsStore, so they share one lock. Otherwise two saves at once overwrite each other
_LOCK = threading.RLock()


class SettingsStore:
    """系统设置持久化存储，支持原子写入与快照读取 / Settings store with atomic writes and snapshots."""

    def __init__(self, settings_path: Union[str, Path]) -> None:
        """初始化设置存储路径 / Initialize store with target JSON file path."""
        self.path = Path(settings_path)
        self._lock = _LOCK

    def load(self) -> SystemSettings:
        """加载设置；文件不存在时返回默认值，文件损坏时抛出异常 / Load settings; defaults if missing, error if corrupt."""
        with self._lock:
            if not self.path.exists():
                return default_settings()

            try:
                raw_text = self.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise SettingsCorruptionError(
                    path=self.path,
                    message=f"无法读取设置文件：{exc} / Failed to read settings file: {exc}",
                ) from exc

            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise SettingsCorruptionError(
                    path=self.path,
                    message=f"设置文件 JSON 损坏：{exc} / Settings file contains invalid JSON: {exc}",
                ) from exc

            if not isinstance(payload, dict):
                raise SettingsCorruptionError(
                    path=self.path,
                    message="设置文件根节点必须是 JSON 对象 / Settings file root must be a JSON object.",
                )

            return SystemSettings.from_dict(payload)

    def _write_atomic(self, settings: SystemSettings) -> None:
        """通过同目录临时文件 + os.replace 原子写入 / Write atomically via same-directory temp file and os.replace."""
        parent = self.path.parent
        parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(settings.to_dict(), ensure_ascii=False, indent=2) + "\n"

        tmp_path: Union[str, None] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(parent),
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, str(self.path))
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def update(self, changes: Mapping[str, Any]) -> SystemSettings:
        """原子校验并合并更新设置；任一字段失败时不写入文件 / Atomically validate, merge, and persist changes."""
        if not isinstance(changes, Mapping):
            raise SettingsValidationError(
                field="settings",
                code=ERROR_INVALID_SETTINGS_PAYLOAD,
                message="更新内容必须是字典 / Update changes must be a mapping.",
            )

        with self._lock:
            for key in changes.keys():
                if not isinstance(key, str) or key not in KNOWN_FIELDS:
                    raise SettingsValidationError(
                        field=str(key),
                        code=ERROR_UNKNOWN_FIELD,
                        message=f"未知设置项 {key!r} / Unknown setting field {key!r}.",
                    )

            current = self.load()
            candidate = current.to_dict()
            # 深拷贝输入值以防止调用方后续修改污染 / Deep-copy input values to isolate from caller mutations.
            candidate.update(copy.deepcopy(dict(changes)))
            validated = validate_settings_dict(candidate)
            self._write_atomic(validated)
            return validated.snapshot()

    def reset_defaults(self) -> SystemSettings:
        """恢复默认设置并原子持久化 / Restore default settings and persist atomically."""
        with self._lock:
            defaults = default_settings()
            self._write_atomic(defaults)
            return defaults.snapshot()

    def snapshot_for_new_operations(self) -> SystemSettings:
        """为新操作生成深拷贝隔离快照 / Return an isolated snapshot for newly started operations."""
        return self.load().snapshot()

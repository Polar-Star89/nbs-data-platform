"""A15 系统设置模块单元测试 / Unit tests for A15 system settings module."""

from __future__ import annotations

import dataclasses
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import settings as settings_mod
from settings import (
    ERROR_CORRUPT_SETTINGS,
    ERROR_IMMUTABLE_SAFETY_RULE,
    ERROR_INVALID_INTERVAL,
    ERROR_INVALID_LANGUAGE,
    ERROR_INVALID_LOG_LEVEL,
    ERROR_INVALID_LOG_TO_FILE,
    ERROR_INVALID_MAX_RETRIES,
    ERROR_INVALID_MODE,
    ERROR_INVALID_RETRY_BACKOFF,
    ERROR_INVALID_SETTINGS_PAYLOAD,
    ERROR_INVALID_STORAGE_DIR,
    ERROR_MISSING_FIELD,
    ERROR_UNKNOWN_FIELD,
    SettingsCorruptionError,
    SettingsStore,
    SettingsValidationError,
    default_settings,
    requires_explicit_confirmation,
    validate_settings_dict,
)


class TestSystemSettings(unittest.TestCase):
    """覆盖默认值、持久化、校验规则、原子更新与快照隔离 / Tests covering defaults, persistence, validation, atomicity, and snapshots."""

    def setUp(self) -> None:
        """创建隔离临时目录 / Create an isolated temporary directory per test."""
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.settings_path = self.root / "settings.json"
        self.store = SettingsStore(self.settings_path)

    def tearDown(self) -> None:
        """清理临时目录 / Clean up the temporary directory."""
        self.tmpdir.cleanup()

    def _assert_validation_error(self, field: str, code: str, fn) -> None:
        """断言抛出预期的字段与错误码 / Assert callable raises SettingsValidationError with expected field and code."""
        with self.assertRaises(SettingsValidationError) as ctx:
            fn()
        self.assertEqual(ctx.exception.field, field)
        self.assertEqual(ctx.exception.code, code)

    def test_defaults_when_file_missing(self) -> None:
        """文件不存在时返回默认值且不隐式创建文件 / Return defaults when file is missing without creating it."""
        loaded = self.store.load()
        self.assertFalse(self.settings_path.exists())
        self.assertEqual(loaded.language, "zh")
        self.assertEqual(loaded.default_mode, "fill")
        self.assertEqual(loaded.storage_dir, "data")
        self.assertEqual(loaded.request_interval_min, 2.0)
        self.assertEqual(loaded.request_interval_max, 5.0)
        self.assertEqual(loaded.max_retries, 3)
        self.assertEqual(loaded.retry_backoff_seconds, [10, 30, 60])
        self.assertEqual(loaded.log_level, "INFO")
        self.assertTrue(loaded.log_to_file)
        self.assertTrue(loaded.stop_on_access_limit)

    def test_save_and_reload_across_instances(self) -> None:
        """通过新 SettingsStore 实例验证保存与重新加载 / Verify persistence across a new SettingsStore instance."""
        custom_dir = self.root / "custom_storage"
        updated = self.store.update(
            {
                "language": "en",
                "default_mode": "refresh",
                "storage_dir": str(custom_dir),
                "request_interval_min": 2.5,
                "request_interval_max": 4,
                "max_retries": 2,
                "retry_backoff_seconds": [5, 15.5],
                "log_level": "DEBUG",
                "log_to_file": False,
            }
        )
        self.assertTrue(self.settings_path.exists())
        reloaded = SettingsStore(self.settings_path).load()
        self.assertEqual(reloaded, updated)
        self.assertEqual(reloaded.language, "en")
        self.assertEqual(reloaded.default_mode, "refresh")
        self.assertEqual(reloaded.storage_dir, str(custom_dir))
        self.assertEqual(reloaded.request_interval_min, 2.5)
        self.assertEqual(reloaded.request_interval_max, 4.0)
        self.assertEqual(reloaded.max_retries, 2)
        self.assertEqual(reloaded.retry_backoff_seconds, [5, 15.5])
        self.assertEqual(reloaded.log_level, "DEBUG")
        self.assertFalse(reloaded.log_to_file)
        self.assertTrue(reloaded.stop_on_access_limit)

    def test_reset_defaults(self) -> None:
        """重置默认设置并持久化 / Reset settings back to defaults and persist them."""
        self.store.update({"language": "en", "log_level": "ERROR", "max_retries": 0, "retry_backoff_seconds": []})
        reset = self.store.reset_defaults()
        self.assertEqual(reset, default_settings())
        reloaded = SettingsStore(self.settings_path).load()
        self.assertEqual(reloaded, default_settings())

    def test_corrupt_json_and_non_object_root(self) -> None:
        """损坏的 JSON 或非对象根节点必须明确报错 / Corrupt JSON or non-object roots raise SettingsCorruptionError."""
        self.settings_path.write_text("{invalid json", encoding="utf-8")
        with self.assertRaises(SettingsCorruptionError) as ctx:
            self.store.load()
        self.assertEqual(ctx.exception.code, ERROR_CORRUPT_SETTINGS)
        self.assertEqual(ctx.exception.path, str(self.settings_path))

        self.settings_path.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        with self.assertRaises(SettingsCorruptionError) as ctx_root:
            self.store.load()
        self.assertEqual(ctx_root.exception.code, ERROR_CORRUPT_SETTINGS)

    def test_corrupt_file_not_overwritten_on_update(self) -> None:
        """文件损坏时调用 update 不得覆盖原文件 / Calling update on a corrupt file must not overwrite it."""
        raw = "{broken"
        self.settings_path.write_text(raw, encoding="utf-8")
        with self.assertRaises(SettingsCorruptionError):
            self.store.update({"language": "en"})
        self.assertEqual(self.settings_path.read_text(encoding="utf-8"), raw)

    def test_atomic_write_failure_preserves_existing_file(self) -> None:
        """原子写入失败时保留原有设置文件且不留临时文件 / Failed atomic replace preserves old file and cleans temp files."""
        self.store.update({"language": "en"})
        original_text = self.settings_path.read_text(encoding="utf-8")

        with mock.patch.object(settings_mod.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.update({"log_level": "WARNING"})

        self.assertEqual(self.settings_path.read_text(encoding="utf-8"), original_text)
        leftover_tmp = [p for p in self.root.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftover_tmp, [])

    def test_invalid_language(self) -> None:
        """拒绝非法语言选项 / Reject invalid language values."""
        for bad in ("fr", "ZH", "", None, 123):
            self._assert_validation_error(
                "language",
                ERROR_INVALID_LANGUAGE,
                lambda v=bad: self.store.update({"language": v}),
            )

    def test_invalid_mode(self) -> None:
        """拒绝非法默认模式 / Reject invalid default_mode values."""
        for bad in ("overwrite", "FILL", "", None, True):
            self._assert_validation_error(
                "default_mode",
                ERROR_INVALID_MODE,
                lambda v=bad: self.store.update({"default_mode": v}),
            )

    def test_invalid_storage_dir(self) -> None:
        """拒绝空路径、空白、空字节及已存在普通文件 / Reject empty, whitespace, null byte, and existing file paths."""
        existing_file = self.root / "not_a_dir.txt"
        existing_file.write_text("content", encoding="utf-8")

        for bad in ("", "   ", "bad\x00dir", str(existing_file), None, 42):
            self._assert_validation_error(
                "storage_dir",
                ERROR_INVALID_STORAGE_DIR,
                lambda v=bad: self.store.update({"storage_dir": v}),
            )

    def test_storage_dir_change_preserves_old_files(self) -> None:
        """修改存储目录绝不删除或移动旧目录中的文件 / Changing storage_dir never deletes or moves existing files."""
        old_dir = self.root / "old_data"
        old_dir.mkdir()
        sentinel = old_dir / "keep.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        new_dir = self.root / "new_data"

        self.store.update({"storage_dir": str(old_dir)})
        updated = self.store.update({"storage_dir": str(new_dir)})

        self.assertEqual(updated.storage_dir, str(new_dir))
        self.assertTrue(sentinel.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
        self.assertFalse(new_dir.exists())

    def test_invalid_intervals(self) -> None:
        """拒绝非法请求间隔（<=0、布尔、非数字、NaN/Inf、min<1、min>max）/ Reject invalid interval values."""
        invalid_min_cases = [0, -1, 0.5, 0.99, True, False, "2", None, math.nan, math.inf, -math.inf]
        for bad in invalid_min_cases:
            self._assert_validation_error(
                "request_interval_min",
                ERROR_INVALID_INTERVAL,
                lambda v=bad: self.store.update({"request_interval_min": v}),
            )

        invalid_max_cases = [0, -5, True, False, "5", None, math.nan, math.inf, -math.inf]
        for bad in invalid_max_cases:
            self._assert_validation_error(
                "request_interval_max",
                ERROR_INVALID_INTERVAL,
                lambda v=bad: self.store.update({"request_interval_max": v}),
            )

        self._assert_validation_error(
            "request_interval_min",
            ERROR_INVALID_INTERVAL,
            lambda: self.store.update({"request_interval_min": 6.0, "request_interval_max": 5.0}),
        )

    def test_invalid_max_retries(self) -> None:
        """拒绝布尔值、非整数、负数和超过上限的重试次数 / Reject invalid max_retries values."""
        for bad in (True, False, 1.5, "3", None, -1, 11):
            self._assert_validation_error(
                "max_retries",
                ERROR_INVALID_MAX_RETRIES,
                lambda v=bad: self.store.update({"max_retries": v}),
            )

        # 边界值 0（配合空退避列表）与 10 允许 / Boundary values 0 (with empty backoff) and 10 are valid.
        zero = self.store.update({"max_retries": 0, "retry_backoff_seconds": []})
        self.assertEqual(zero.max_retries, 0)
        self.assertEqual(zero.retry_backoff_seconds, [])
        ten = self.store.update({"max_retries": 10, "retry_backoff_seconds": [1]})
        self.assertEqual(ten.max_retries, 10)

    def test_invalid_retry_backoff(self) -> None:
        """拒绝非法退避列表 / Reject invalid retry_backoff_seconds values."""
        for bad in ("10,20", {}, 10, [], [0], [-1], [True], ["10"], [math.nan], [math.inf]):
            self._assert_validation_error(
                "retry_backoff_seconds",
                ERROR_INVALID_RETRY_BACKOFF,
                lambda v=bad: self.store.update({"retry_backoff_seconds": v}),
            )

    def test_invalid_log_level_and_log_to_file(self) -> None:
        """拒绝非法日志级别及非布尔 log_to_file / Reject invalid log_level and non-boolean log_to_file."""
        for bad in ("TRACE", "info", "", None, 20):
            self._assert_validation_error(
                "log_level",
                ERROR_INVALID_LOG_LEVEL,
                lambda v=bad: self.store.update({"log_level": v}),
            )
        for bad in ("true", 1, 0, None):
            self._assert_validation_error(
                "log_to_file",
                ERROR_INVALID_LOG_TO_FILE,
                lambda v=bad: self.store.update({"log_to_file": v}),
            )

    def test_immutable_stop_on_access_limit(self) -> None:
        """禁止关闭或篡改 stop_on_access_limit / Reject disabling or tampering with stop_on_access_limit."""
        for bad in (False, 0, 1, "true", None):
            self._assert_validation_error(
                "stop_on_access_limit",
                ERROR_IMMUTABLE_SAFETY_RULE,
                lambda v=bad: self.store.update({"stop_on_access_limit": v}),
            )

        # 直接篡改文件也无法绕过保护 / Direct file tampering is also rejected on load.
        payload = default_settings().to_dict()
        payload["stop_on_access_limit"] = False
        self.settings_path.write_text(json.dumps(payload), encoding="utf-8")
        self._assert_validation_error(
            "stop_on_access_limit",
            ERROR_IMMUTABLE_SAFETY_RULE,
            self.store.load,
        )

    def test_unknown_missing_and_bad_payload(self) -> None:
        """拒绝未知字段、缺失字段及非字典载荷 / Reject unknown fields, missing fields, and non-mapping payloads."""
        self._assert_validation_error(
            "bogus_key",
            ERROR_UNKNOWN_FIELD,
            lambda: self.store.update({"bogus_key": 1}),
        )
        self._assert_validation_error(
            "settings",
            ERROR_INVALID_SETTINGS_PAYLOAD,
            lambda: self.store.update(["not", "a", "dict"]),  # type: ignore[arg-type]
        )
        partial = default_settings().to_dict()
        del partial["log_level"]
        self._assert_validation_error(
            "log_level",
            ERROR_MISSING_FIELD,
            lambda: validate_settings_dict(partial),
        )

    def test_atomic_update_preserves_old_settings_on_error(self) -> None:
        """部分字段合法但整体校验失败时，不得保存任何更改 / Partial valid changes are discarded when any field fails."""
        self.store.update({"language": "en", "log_level": "WARNING"})
        before = self.store.load()

        self._assert_validation_error(
            "stop_on_access_limit",
            ERROR_IMMUTABLE_SAFETY_RULE,
            lambda: self.store.update(
                {
                    "language": "zh",
                    "log_level": "ERROR",
                    "stop_on_access_limit": False,
                }
            ),
        )
        self.assertEqual(self.store.load(), before)

    def test_requires_explicit_confirmation(self) -> None:
        """刷新模式始终需要显式确认（即使设为默认模式）/ refresh always requires confirmation even when default_mode is refresh."""
        self.store.update({"default_mode": "refresh"})
        self.assertTrue(requires_explicit_confirmation("refresh"))
        self.assertFalse(requires_explicit_confirmation("fill"))
        self._assert_validation_error(
            "mode",
            ERROR_INVALID_MODE,
            lambda: requires_explicit_confirmation("invalid"),
        )

    def test_snapshot_isolation_and_immutability(self) -> None:
        """快照与后续更新及外部列表修改完全隔离 / Snapshots are frozen and isolated from subsequent updates and mutations."""
        snap = self.store.snapshot_for_new_operations()
        self.assertEqual(snap.language, "zh")
        self.assertEqual(snap.retry_backoff_seconds, [10, 30, 60])

        # 属性不可变 / Dataclass fields are immutable.
        with self.assertRaises(dataclasses.FrozenInstanceError):
            snap.language = "en"  # type: ignore[misc]

        # 外部修改传入的退避列表不影响存储 / Mutating caller list after update does not affect stored settings.
        caller_backoff = [2, 4, 8]
        updated = self.store.update({"language": "en", "retry_backoff_seconds": caller_backoff})
        caller_backoff.append(999)
        self.assertEqual(updated.retry_backoff_seconds, [2, 4, 8])
        self.assertEqual(self.store.load().retry_backoff_seconds, [2, 4, 8])

        # 旧快照不受后续更新影响 / Earlier snapshot stays untouched after store updates.
        self.assertEqual(snap.language, "zh")
        self.assertEqual(snap.retry_backoff_seconds, [10, 30, 60])

        # 修改 to_dict() 导出结果不影响快照 / Mutating to_dict() output does not affect snapshot.
        exported = snap.to_dict()
        exported["retry_backoff_seconds"].append(123)
        self.assertEqual(snap.retry_backoff_seconds, [10, 30, 60])


if __name__ == "__main__":
    unittest.main()

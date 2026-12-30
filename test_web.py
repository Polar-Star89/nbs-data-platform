"""
A09 双语六页前端管理台壳 - 离线静态校验测试套件
A09 Bilingual 6-Page Web Shell - Offline Static Verification Suite

仅使用 Python 标准库，确保无需安装任何第三方依赖即可运行：
Uses Python stdlib only so it runs without extra packages:
    python3 -m unittest test_web.py -v
"""

import http.server
import json
import re
import threading
import unittest
import urllib.request
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent
WEB_DIR = REPO_ROOT / "web"

EXPECTED_WEB_FILES = [
    "index.html",
    "styles.css",
    "i18n.js",
    "app.js",
    "README.md",
]

EXPECTED_ROUTES = [
    "overview",
    "catalog",
    "tasks",
    "raw",
    "schedules",
    "settings",
]


def load_i18n_dict() -> dict:
    """从 web/i18n.js 提取并严格解析 JSON 双语词典 / Extract & parse strict JSON dict from web/i18n.js."""
    content = (WEB_DIR / "i18n.js").read_text(encoding="utf-8")
    match = re.search(
        r"/\*\s*I18N_DICT_START\s*\*/\s*window\.NBS_I18N\s*=\s*(\{.*\})\s*;\s*/\*\s*I18N_DICT_END\s*\*/",
        content,
        flags=re.DOTALL,
    )
    if not match:
        raise AssertionError("Could not locate I18N_DICT_START/END JSON block in web/i18n.js")
    return json.loads(match.group(1))


class TestWebShellA09(unittest.TestCase):
    """A09 前端壳结构、离线依赖与双语一致性测试 / Structure, offline, and i18n parity checks."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.index_html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        cls.styles_css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")
        cls.i18n_js = (WEB_DIR / "i18n.js").read_text(encoding="utf-8")
        cls.app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    def test_required_files_exist_and_non_empty(self) -> None:
        """所有必需的 web/* 文件均应存在且非空 / All web/* files must exist and be non-empty."""
        for filename in EXPECTED_WEB_FILES:
            path = WEB_DIR / filename
            self.assertTrue(path.is_file(), f"Missing file: {path}")
            self.assertGreater(path.stat().st_size, 0, f"Empty file: {path}")

    def test_zero_external_http_references_in_assets(self) -> None:
        """HTML/CSS/JS 中不得出现任何 http:// 或 https:// 外部引用 / No http(s) URLs in HTML/CSS/JS."""
        pattern = re.compile(r"https?://", flags=re.IGNORECASE)
        for name, text in [
            ("index.html", self.index_html),
            ("styles.css", self.styles_css),
            ("i18n.js", self.i18n_js),
            ("app.js", self.app_js),
        ]:
            matches = pattern.findall(text)
            self.assertEqual(matches, [], f"Found external URL scheme in web/{name}: {matches}")

    def test_i18n_parses_cleanly_with_identical_zh_en_keys(self) -> None:
        """zh 与 en 词典必须解析成功、键集合完全一致且无空值 / Identical non-empty keys in zh and en."""
        data = load_i18n_dict()
        self.assertIn("zh", data)
        self.assertIn("en", data)

        zh_keys = set(data["zh"].keys())
        en_keys = set(data["en"].keys())
        missing_in_en = sorted(zh_keys - en_keys)
        extra_in_en = sorted(en_keys - zh_keys)

        self.assertEqual(missing_in_en, [], f"Keys missing in en: {missing_in_en}")
        self.assertEqual(extra_in_en, [], f"Extra keys in en: {extra_in_en}")

        for lang in ("zh", "en"):
            for key, value in data[lang].items():
                self.assertIsInstance(value, str, f"{lang}.{key} must be a string")
                self.assertTrue(value.strip(), f"{lang}.{key} must not be empty")

    def test_html_i18n_keys_exist_in_dictionary(self) -> None:
        """HTML 中引用的所有 data-i18n* 键均应存在于双语词典 / All HTML data-i18n* keys must exist."""
        data = load_i18n_dict()
        zh_keys = set(data["zh"].keys())
        refs = set(
            re.findall(
                r'data-i18n(?:-[a-z-]+)?="([^"]+)"',
                self.index_html,
            )
        )
        missing = sorted(refs - zh_keys)
        self.assertEqual(missing, [], f"HTML references missing i18n keys: {missing}")

    def test_six_page_routes_exist(self) -> None:
        """六个标准页面路由容器与导航按钮均应存在 / All 6 routes must exist in nav and main sections."""
        for route in EXPECTED_ROUTES:
            self.assertIn(f'data-route="{route}"', self.index_html, f"Missing nav button for {route}")
            self.assertIn(f'id="page-{route}"', self.index_html, f"Missing section #page-{route}")
            self.assertIn(f'data-page="{route}"', self.index_html, f"Missing data-page={route}")

    def test_language_toggle_and_raw_source_markers(self) -> None:
        """顶部语言切换按钮与 data-raw-source='true' 标记必须存在 / Toggle & raw-source markers required."""
        self.assertIn('id="btn-lang-toggle"', self.index_html)
        self.assertIn('data-lang-toggle="true"', self.index_html)
        self.assertIn('data-raw-source="true"', self.index_html)
        self.assertIn('data-raw-source', self.app_js)
        self.assertIn("data-raw-source", self.i18n_js)

    def test_preflight_modal_and_adapter_boundary(self) -> None:
        """预检弹窗、防连点确认与 window.NBS_API 边界均应就绪 / Preflight modal & API adapter present."""
        for element_id in [
            "btn-open-preflight",
            "preflight-modal",
            "pf-plan-name",
            "pf-mode-label",
            "pf-db-count",
            "pf-table-count",
            "pf-reusable-count",
            "pf-network-count",
            "pf-unknown-count",
            "btn-preflight-cancel",
            "btn-preflight-confirm",
        ]:
            self.assertIn(f'id="{element_id}"', self.index_html, f"Missing preflight element #{element_id}")

        self.assertIn("window.NBS_API", self.app_js)
        self.assertIn("nbs_lang", self.app_js)
        self.assertIn("nbs_page", self.app_js)
        self.assertIn("nbs_active_task_id", self.app_js)
        self.assertIn("preflightSubmitting", self.app_js)
        self.assertIn('id="catalog-stale-banner"', self.index_html)
        api_js = (WEB_DIR / "api.js").read_text(encoding="utf-8")
        self.assertIn("AbortController", api_js)
        self.assertIn("clearTimeout", api_js)
        self.assertIn('"TIMEOUT"', api_js)

    def test_low_window_keeps_the_buttons(self) -> None:
        """窗口再矮，弹窗也不能超出屏幕：中间滚动，标题和按钮不动 / In a low window only the middle part scrolls, title and buttons stay."""
        def rule(selector: str) -> str:
            return re.search(rf"^{re.escape(selector)} \{{(.*?)\}}", self.styles_css, flags=re.DOTALL | re.MULTILINE).group(1)

        self.assertRegex(rule(".modal-dialog"), r"max-height:\s*100%")
        self.assertRegex(rule(".modal-dialog"), r"flex-direction:\s*column")
        self.assertRegex(rule(".modal-body"), r"overflow-y:\s*auto")
        self.assertRegex(rule(".modal-body"), r"min-height:\s*0")
        self.assertRegex(rule(".modal-header, .modal-footer, .modal-body > *"), r"flex-shrink:\s*0")
        # 角上的提示不能盖住弹窗的按钮，也不能挡住点击 / the messages in the corner must not cover the buttons or take the click
        self.assertRegex(rule(".toast-region"), r"pointer-events:\s*none")
        self.assertRegex(rule("body:has(#preflight-modal:not([hidden])) .toast-region"), r"bottom:\s*100px")

    def test_safety_rule_and_no_trim_inputs(self) -> None:
        """需明确包含不可关闭的 401/403/429 规则，且目录页不含裁剪输入框 / Safety & no-trim checks."""
        self.assertIn("401, 403, 429", self.index_html)
        catalog_match = re.search(
            r'<section[^>]*id="page-catalog".*?</section>',
            self.index_html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(catalog_match, "Could not isolate #page-catalog section")
        catalog_html = catalog_match.group(0)
        for forbidden_attr in ["start-period", "end-period", "region-filter", "indicator-filter"]:
            self.assertNotIn(forbidden_attr, catalog_html)

    def test_offline_stdlib_http_server_serves_assets(self) -> None:
        """使用 Python 标准库 http.server 验证离线静态资源均可返回 200 / Smoke-test local http.server."""

        class QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(WEB_DIR), **kwargs)

            def log_message(self, format, *args):
                # 静默测试输出 / Silence request logs during unittest
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for asset in ["index.html", "styles.css", "i18n.js", "app.js"]:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/{asset}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200, f"Unexpected HTTP status for {asset}")
                    body = resp.read()
                    self.assertGreater(len(body), 0, f"Empty response body for {asset}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()

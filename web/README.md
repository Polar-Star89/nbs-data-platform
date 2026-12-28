# NBS 数据采集平台网页 / NBS data platform web page

六个页面：首页、数据目录、采集任务、原始数据、定时更新、系统设置。只用 HTML、CSS 和原生 JavaScript，不从外部网站加载任何东西。

Six pages: overview, catalog, tasks, original data, schedules and settings. Only HTML, CSS and plain JavaScript, nothing is loaded from other websites.

## 打开 / Open

页面需要后端，直接打开 `index.html` 没有数据。在项目根目录运行：

The page needs the backend. Run this in the main folder of the project:

```bash
python server.py
```

然后打开 / then open `http://127.0.0.1:8000`。

## 文件 / Files

| 文件 / File | 作用 / Purpose |
|---|---|
| `index.html` | 六个页面和预检窗口的结构 / structure of the six pages and the preflight window |
| `styles.css` | 外观 / look |
| `i18n.js` | 全部中英文文字 / all texts in Chinese and English |
| `api.js` | 向后端发请求，只有这个文件会联系后端 / the only file that talks to the backend |
| `app.js` | 读取数据、显示和处理点击 / loads data, shows it and handles clicks |

## 规则 / Rules

- 没有演示数据，读不到时显示错误。 / There is no demo data. If something cannot be loaded, an error is shown.
- 切换语言时保留当前页面、勾选、草稿和窗口。网站的表名、指标名、数值和单位保持原文。 / Changing the language keeps the page, the choices, drafts and windows. Texts from the website are never translated.
- 只能选整个库、分类或整张表。期间、地区和指标的筛选只在“原始数据”页，不联网。 / Only whole databases, folders or tables can be chosen. Filters for periods, areas and indicators are only on the original data page, without any request.
- 内容变少的新版本不会自动换上。用户在“原始数据”页看过清单并再次确认，才会换上。确认后显示“正在切换”，结束时以后端回答的版本为准，不猜。 / A new version that has less is never used by itself. The user must look at the list on the original data page and confirm it. Then the page says that it is switching, and at the end it shows which version the backend says is in use.
- 采集前一定先预检再确认，定时更新除外。 / Every fetch needs a preflight and a confirmation, except schedules.

## 测试 / Tests

`test_web.py` 检查文件和文字，`test_page.py` 在 macOS 自带的 JavaScript 引擎里运行 `app.js`，后端是真的，国家统计局网站是假的。测试看不到外观。

`test_web.py` checks the files and texts. `test_page.py` runs `app.js` in the JavaScript engine of macOS with the real backend and a fake website. The tests cannot see how the page looks.

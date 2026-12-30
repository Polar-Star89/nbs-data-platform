/**
 * NBS 数据采集平台：六个页面的状态和显示 / the state and the display of the six pages
 *
 * 每个页面分两步：load… 向后端要数据，放进 state；render… 只用 state 画页面。
 * 切换语言只重画，不重新请求，所以选择、筛选、草稿、窗口和任务都不变。
 * Every page has two steps: load… asks the backend and fills state, render… draws only from state.
 * Changing the language only draws again, so selections, filters, drafts, the window and the task stay.
 */
(function () {
  "use strict";

  const api = window.NBS_API;
  const i18n = window.NBS_I18N_UTIL;
  const t = i18n.t;
  const $ = (id) => document.getElementById(id);
  const ROUTES = ["overview", "catalog", "tasks", "raw", "schedules", "settings"];
  const STORAGE = { language: "nbs_lang", page: "nbs_page", task: "nbs_active_task_id" };
  const ACTIVE = ["waiting", "running"];
  const LOG_LINES = 1000; // 页面上最多留几行日志 / how many log lines stay on the page
  const POLL_MS = 2000;

  /* ---------- 小工具 / small helpers ---------- */

  // 无痕模式下可能不能保存，不影响使用 / saving can fail in private mode, the page still works
  function remember(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch (_err) { /* 不保存也能用 / fine without it */ }
  }

  // 读回浏览器记住的内容 / read what the browser remembers
  function recall(key) {
    try { return localStorage.getItem(key); } catch (_err) { return null; }
  }

  // 建一个元素。文字总是当文字放进去，不会变成网页代码 / make an element, texts are never read as HTML
  function el(tag, props, ...children) {
    const node = document.createElement(tag);
    Object.entries(props || {}).forEach(([key, value]) => {
      if (value === undefined || value === null || value === false) return;
      if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (key === "class") node.className = value;
      else if (key in node && key !== "list") node[key] = value;
      else node.setAttribute(key, value);
    });
    node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
    return node;
  }

  // 网站或程序的原文，切换语言时不翻译 / original text, it is never translated
  const raw = (text, tag) => el(tag || "span", { "data-raw-source": "true" }, String(text));
  // 有颜色的状态标签 / a status with a color
  const badge = (text, kind) => el("span", { class: `status-badge badge-${kind}` }, text);
  // 小按钮 / a small button
  const button = (text, onclick, more) => el("button", { type: "button", class: "btn btn-sm btn-secondary", onclick, ...more }, text);
  // 下拉框里的一项 / one choice of a list
  const option = (value, text, more) => el("option", { value, ...more }, text);
  // 换掉一个位置里的全部内容 / replace everything inside a place
  const fill = (id, ...children) => $(id).replaceChildren(...children.flat());
  // 换掉一个位置的文字 / replace the text of a place
  const text = (id, value) => { $(id).textContent = value; };

  // "2026-12-27T23:07:55.114824" -> "2026-12-27 23:07:55"。写了时区的换成本机时间 / times with a zone become local time
  function when(value) {
    if (!value) return "—";
    if (!/(Z|[+-]\d\d:\d\d)$/.test(value)) return value.slice(0, 19).replace("T", " ");
    const d = new Date(value);
    // 两位数：3 -> 03 / two digits: 3 -> 03
    const two = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())} ${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`;
  }

  // 表的名称，也就是它在目录里的位置；页面还不知道时只能写编号 / the name of a table is its place in the catalog, or its key if the page does not know it yet
  const tableName = (key) => ((state.saved || []).find((x) => x.key === key) || {}).path || key;

  // 有固定文案的错误用文案，其他的按现在的语言显示程序写的原因。文案里带的原因也要翻译
  // known codes have a text here, others show the reason of the program in the language of the page. A reason inside a text is translated too
  function errorText(error) {
    const key = `error.${error.code}`;
    if (t(key) !== key) return t(key, { message: i18n.reason(error.message || "") });
    return i18n.reason(error.message || error);
  }

  // 文件损坏或不能接受时，还要写明是哪张表 / if a file is damaged or a version cannot be accepted, also name the table
  function errorWithTable(error) {
    const named = error.table && ["DAMAGED", "NOT_ACCEPTABLE"].includes(error.code);
    return named ? t("error.ofTable", { table: tableName(error.table), reason: errorText(error) }) : errorText(error);
  }

  // 在角上短暂显示一条消息 / show a message for a few seconds
  function toast(message, kind) {
    const node = el("div", { class: `toast${kind ? ` toast-${kind}` : ""}` }, message);
    $("toast-region").append(node);
    setTimeout(() => node.remove(), kind === "danger" ? 7000 : 3500);
  }

  // 显示能不能连上后端 / show whether the backend answers
  function setOnline(online) {
    state.online = online;
    const node = $("topbar-api-status");
    node.className = `status-badge badge-${online ? "success" : "danger"}`;
    node.textContent = t(online ? "topbar.online" : "topbar.offline");
  }

  // 运行一次操作，出错时显示原因。返回 undefined 表示没成功 / run something and show why it failed
  async function attempt(action) {
    try {
      const result = await action();
      // 目录仍处于刷新失败/旧缓存状态时，其他接口成功不得将其误标回“后端已连接”
      // Do not flip topbar back to connected while catalog refresh is still stale/failed
      if (!state.catalogStale) setOnline(true);
      return result;
    } catch (error) {
      if (!error || !error.code) console.error(error);
      if (error && (error.code === "NETWORK" || error.code === "TIMEOUT")) setOnline(false);
      toast(errorWithTable(error || {}), "danger");
      return undefined;
    }
  }

  // 删除按钮要点两次 / a delete button needs two clicks
  function deleteButton(action) {
    const node = button(t("common.delete"), () => {
      if (node.dataset.sure) return action();
      node.dataset.sure = "1";
      node.textContent = t("common.confirmDelete");
      setTimeout(() => { delete node.dataset.sure; node.textContent = t("common.delete"); }, 4000);
      return undefined;
    });
    return node;
  }

  /* ---------- 状态 / state ---------- */

  const NEW_SCHEDULE = { name: "", plan_id: "", frequency: "weekly", day_of_week: 0, day_of_month: 1, time: "03:00", mode: "refresh", enabled: true };
  const NO_FILTER = { areas: [], from: "", to: "", indicator: "", keyword: "" };

  const savedTask = Number(recall(STORAGE.task));
  const state = {
    lang: recall(STORAGE.language) === "en" ? "en" : "zh",
    route: ROUTES.includes(recall(STORAGE.page)) ? recall(STORAGE.page) : "overview",
    online: true,
    overview: null,
    tree: null, catalogStale: null, tables: new Map(), selected: new Set(), expanded: new Set(), search: "",
    planName: "", loadedPlan: null, mode: "fill", modeTouched: false, plans: [],
    block: null, disk: null, preflight: null, preflightChoice: null, preflightSubmitting: false, refreshConfirmed: false,
    taskId: savedTask > 0 ? savedTask : null, task: null, tasks: [], logs: [], onlyFailed: false,
    saved: null, tableSearch: "", tableKey: null, versions: [], version: null, view: "grid", filter: { ...NO_FILTER }, typing: false, page: 1,
    preview: null, grid: null, compareWith: null, changes: null,
    schedules: [], schedule: { ...NEW_SCHEDULE }, scheduleId: null, scheduleDirty: false, catalogChanges: null, catalogs: [], openCatalog: null,
    settings: null, draft: {}
  };

  /* ---------- 导航 / navigation ---------- */

  // 换到另一页并读取它的数据 / open another page and load its data
  function navigate(route) {
    state.route = route;
    remember(STORAGE.page, route);
    document.querySelectorAll(".page-view").forEach((page) => {
      page.hidden = page.dataset.page !== route;
      page.classList.toggle("active", !page.hidden);
    });
    document.querySelectorAll("#sidebar-nav .nav-item").forEach((item) => {
      const here = item.dataset.route === route;
      item.classList.toggle("active", here);
      if (here) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    });
    renderHeading();
    $("sidebar").classList.remove("open");
    $("sidebar-backdrop").hidden = true;
    return attempt(LOAD[route]);
  }

  // 页面标题 / the title of the page
  function renderHeading() {
    text("topbar-page-title", t(`${state.route}.title`));
    text("topbar-page-subtitle", t(`${state.route}.subtitle`));
  }

  /* ---------- 1. 首页 / overview ---------- */

  // 读取首页的统计 / load the numbers of the first page
  async function loadOverview() {
    state.overview = await api.overview();
    renderOverview();
  }

  // 显示首页的统计 / show the numbers of the first page
  function renderOverview() {
    const d = state.overview;
    if (!d) return;
    $("overview-empty-state").hidden = !d.is_empty_catalog;
    $("overview-kpi-grid").hidden = d.is_empty_catalog;
    $("overview-detail-grid").hidden = d.is_empty_catalog;
    // 0.123 -> 12.3%，没有分母时是 — / a rate as text, — without a denominator
    const percent = (rate) => (rate === null ? "—" : `${(rate * 100).toFixed(1)}%`);
    const numbers = { total: d.catalog_total, collected: d.collected_tables, complete: d.complete_tables, coverage: percent(d.coverage_rate),
      unknown: d.unknown_tables, incomplete: d.incomplete_tables, active: d.running_tasks, errors: d.error_tasks };
    Object.entries(numbers).forEach(([name, value]) => text(`kpi-${name}`, value));
    text("kpi-coverage-foot", t("overview.kpiCoverageFoot", { complete: d.complete_tables, total: d.coverage_denominator }));
    text("kpi-active-foot", t("overview.kpiActiveFoot", { paused: d.paused_tasks }));
    const parts = { complete: d.complete_tables, incomplete: d.incomplete_tables, unknown: d.unknown_tables, uncollected: d.not_collected_tables };
    Object.entries(parts).forEach(([name, value]) => {
      $(`seg-${name}`).style.width = `${d.catalog_total ? (value / d.catalog_total) * 100 : 0}%`;
      text(`legend-${name}`, value);
    });
    const heads = ["overview.colDatabase", "overview.colTotal", "overview.kpiCollected", "complete.complete", "complete.incomplete", "complete.unknown", "overview.colCoverage"];
    fill("overview-databases", el("thead", {}, el("tr", {}, heads.map((key) => el("th", {}, t(key))))),
      el("tbody", {}, Object.values(d.by_database).map((x) => el("tr", {}, el("td", {}, t(`catalog.dbLabel.${x.db_id}`)),
        [x.catalog_total, x.collected_tables, x.complete_tables, x.incomplete_tables, x.unknown_tables, percent(x.coverage_rate)].map((n) => el("td", { class: "tabular" }, String(n)))))));
    $("overview-orphan").hidden = !d.orphan_collected_tables;
    text("overview-orphan", t("overview.orphan", { count: d.orphan_collected_tables }));
    text("overview-latest-saved", when(d.latest_saved_at));
    fill("overview-recent-tasks", d.recent_tasks.length ? d.recent_tasks.map((x) => el("div", { class: "plan-card" },
      el("div", { class: "plan-card-top" }, el("span", { class: "plan-card-title" }, t("schedules.openTask", { id: x.task_id })), taskBadge(x.status)),
      el("div", { class: "plan-card-meta" }, `${t(`mode.${x.mode}`)} · ${x.total_tables} ${t("common.tablesUnit")} · ${percent(x.progress_ratio)} · ${when(x.updated_at)}`),
      button(t("common.view"), () => openTask(Number(x.detail_ref.task_id))))) : el("div", { class: "log-empty" }, t("overview.noTasks")));
  }

  /* ---------- 2. 目录和方案 / catalog and plans ---------- */

  // 读取目录和方案：目录刷新失败时回退旧缓存并显式提示，同步更新顶栏连接状态
  // load catalog and plans; on catalog failure keep old tree with stale banner and mark backend offline
  async function loadCatalog() {
    let tree;
    try {
      tree = await api.catalogTree();
    } catch (error) {
      state.catalogStale = error || { code: "NETWORK", message: "The backend does not answer" };
      setOnline(false);
      renderCatalog();
      throw error;
    }
    state.catalogStale = null;
    setOnline(true);
    state.tree = tree;
    state.tables = new Map();
    tree.forEach((db) => walk(db, (item) => state.tables.set(item.key, item)));
    // 目录里已经没有的表不能再选 / tables that are gone cannot be chosen any more
    state.selected = new Set([...state.selected].filter((key) => state.tables.has(key)));
    const [plans, overview] = await Promise.all([api.plans(), api.overview()]);
    state.plans = plans;
    state.overview = overview;
    renderCatalog();
  }

  // 对每张表的每个位置调用一次 / once for every place of every table
  function walk(item, action) {
    if (item.type === "table") action(item);
    else (item.children || []).forEach((child) => walk(child, action));
  }

  // 库用页面语言的名称，其他用网站原文 / databases have a name in both languages, others keep the original
  const nameOf = (item) => (item.type === "database" ? t(`catalog.dbLabel.${item.key}`) : item.name);

  // 搜索：名称符合的分类整个留下，否则只留下符合的部分 / a folder that matches stays whole, otherwise only what matches
  function searched(item, words) {
    if (!words || nameOf(item).toLowerCase().includes(words)) return item;
    const children = (item.children || []).map((child) => searched(child, words)).filter(Boolean);
    return children.length ? { ...item, children } : null;
  }

  // 符合搜索的部分 / the part that fits the search
  const visibleTree = () => (state.tree || []).map((db) => searched(db, state.search.trim().toLowerCase())).filter(Boolean);

  // 这一项里全部表的 key，不重复 / the keys of all tables inside, each once
  function keysIn(item) {
    const keys = [];
    walk(item, (table) => keys.push(table.key));
    return keys;
  }

  // 勾选或取消这些表 / choose these tables or not
  function select(keys, wanted) {
    keys.forEach((key) => (wanted(key) ? state.selected.add(key) : state.selected.delete(key)));
    renderTree();
  }

  // 显示目录页 / show the catalog page
  function renderCatalog() {
    renderCatalogStale();
    renderCatalogSummary();
    renderTree();
    renderPlans();
    document.querySelectorAll('input[name="catalog-mode"]').forEach((radio) => { radio.checked = radio.value === state.mode; });
    if ($("catalog-plan-name").value !== state.planName) $("catalog-plan-name").value = state.planName;
  }

  // 显示或清除目录刷新失败的旧缓存横幅 / show or clear the stale-catalog banner
  function renderCatalogStale() {
    const box = $("catalog-stale-banner");
    if (!box) return;
    if (!state.catalogStale) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }
    box.hidden = false;
    box.replaceChildren(
      el("span", { class: "info-banner-title" }, t("catalog.staleTitle")),
      el("span", { class: "info-banner-desc" }, t("catalog.staleReason", { reason: errorText(state.catalogStale) }))
    );
  }

  // 汇总目录健康信息：未读/失败/空目录、多处挂载、变更和已消失表 / Catalog health and change summary
  function renderCatalogSummary() {
    const box = $("catalog-health-summary");
    if (!box) return;
    if (!state.tree || !state.tree.length) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }
    const closed = [], failed = [], empty = [], dupes = [], removed = [], changed = [];
    let unique = 0, archived = 0, imported = 0, pending = 0;
    const seenChange = new Set();
    state.tree.forEach((db) => {
      const s = db.summary || {};
      unique += s.unique_table_count || 0;
      archived += s.archived_count || 0;
      imported += s.imported_count || 0;
      pending += s.pending_folders || 0;
      (s.closed_folders || []).forEach((f) => closed.push({ db: db.key, ...f }));
      (s.failed_folders || []).forEach((f) => failed.push({ db: db.key, ...f }));
      (s.empty_folders || []).forEach((f) => empty.push({ db: db.key, ...f }));
      (s.duplicate_tables || []).forEach((x) => dupes.push({ db: db.key, ...x }));
      (db.removed_tables || []).forEach((x) => removed.push({ db: db.key, ...x }));
      walk(db, (tbl) => {
        if ((tbl.changes || []).length && !seenChange.has(tbl.key)) {
          seenChange.add(tbl.key);
          changed.push({ db: db.key, key: tbl.key, path: tbl.path, changes: tbl.changes });
        }
      });
    });
    const detailBlock = (labelKey, items, renderItem) => items.length
      ? el("details", { class: "catalog-health-details" },
          el("summary", {}, t(labelKey, { count: items.length })),
          el("ul", { class: "catalog-health-list" }, items.map(renderItem)))
      : null;
    box.hidden = false;
    box.replaceChildren(...[
      el("div", { class: "catalog-health-row" },
        el("span", {}, t("catalog.summaryUnique", { count: unique })),
        el("span", {}, t("catalog.summaryArchived", { count: archived })),
        el("span", {}, t("catalog.summaryImported", { count: imported })),
        closed.length > 0 && badge(t("catalog.summaryClosed", { count: closed.length }), "warning"),
        failed.length > 0 && badge(t("catalog.summaryFailed", { count: failed.length }), "danger"),
        pending > 0 && badge(t("catalog.summaryPending", { count: pending }), "info"),
        empty.length > 0 && badge(t("catalog.summaryEmpty", { count: empty.length }), "neutral"),
        dupes.length > 0 && badge(t("catalog.summaryDuplicate", { count: dupes.length }), "neutral"),
        (changed.length + removed.length) > 0 && badge(t("catalog.summaryChanges", { count: changed.length + removed.length }), "warning")),
      detailBlock("catalog.detailClosed", closed, (f) => el("li", {}, `${t(`catalog.dbLabel.${f.db}`)} · `, raw(f.path))),
      detailBlock("catalog.detailFailed", failed, (f) => el("li", {}, `${t(`catalog.dbLabel.${f.db}`)} · `, raw(f.path || f.id || "root"), f.error ? ` — ${i18n.reason(f.error)}` : "")),
      detailBlock("catalog.detailEmpty", empty, (f) => el("li", {}, `${t(`catalog.dbLabel.${f.db}`)} · `, raw(f.path))),
      detailBlock("catalog.detailDuplicate", dupes, (x) => el("li", {}, `${t(`catalog.dbLabel.${x.db}`)} · `, raw(x.name), ` (${x.count})`)),
      detailBlock("catalog.detailRemoved", removed, (x) => el("li", {}, badge(t("change.removed"), "danger"), " ", raw(x.path))),
      detailBlock("catalog.detailChanges", changed, (x) => el("li", {}, x.changes.map((c) => badge(t(`change.${c}`), c === "added" ? "info" : "warning")), " ", raw(x.path)))
    ].filter(Boolean));
  }

  // 显示目录树和计数 / show the tree and the counts
  function renderTree() {
    if (!state.tree) return;
    const known = new Map((state.overview ? state.overview.table_statuses : []).map((x) => [`${x.db_id}:${x.table_id}`, x.completeness]));
    const tree = visibleTree().filter((db) => db.children.length);
    const box = $("catalog-tree-container");
    const scroll = box.parentElement.scrollTop;
    box.replaceChildren(...tree.map((db) => treeNode(db, known)));
    box.parentElement.scrollTop = scroll;
    $("catalog-no-match").hidden = tree.length > 0;
    text("catalog-no-match", t(state.tables.size ? "catalog.noMatch" : "catalog.noCatalog"));
    let places = 0;
    state.tree.forEach((db) => walk(db, (table) => { places += state.selected.has(table.key) ? 1 : 0; }));
    text("catalog-db-count", new Set([...state.selected].map((key) => key.split(":")[0])).size);
    text("catalog-raw-count", places);
    text("catalog-dedup-count", state.selected.size);
  }

  // 树里的一行，展开时带上下级 / one line of the tree, with its children when it is open
  function treeNode(item, known) {
    if (item.type === "table") {
      const status = item.completeness !== undefined && item.completeness !== null ? item.completeness : known.get(item.key);
      const changeBadges = (item.changes || []).map((c) => badge(t(`change.${c}`), c === "added" ? "info" : "warning"));
      const periodTag = item.latest_period ? el("span", { class: "tree-period-tag" }, t("catalog.latestPeriod", { period: item.latest_period })) : null;
      const importTag = item.archived && item.imported === false ? badge(t("catalog.notImported"), "neutral") : null;
      return el("div", { class: "tree-table-row" },
        el("label", { class: "tree-check-label" },
          el("input", { type: "checkbox", checked: state.selected.has(item.key), onchange: (e) => select([item.key], () => e.target.checked) }), raw(item.name)),
        el("span", { class: "tree-table-meta" }, changeBadges, periodTag, importTag, status && completeBadge(status)));
    }
    const isDb = item.type === "database";
    if (item.opened === false) return el("div", { class: "tree-cat-header" }, raw(item.name), " ", badge(t("catalog.notOpened"), "neutral"));
    const open = Boolean(state.search.trim()) || state.expanded.has(item.key);
    const keys = keysIn(item);
    const chosen = keys.filter((key) => state.selected.has(key)).length;
    const box = el("input", { type: "checkbox", checked: keys.length > 0 && chosen === keys.length, disabled: !keys.length, onchange: (e) => select(keys, () => e.target.checked) });
    box.indeterminate = chosen > 0 && chosen < keys.length;
    const toggle = el("button", { type: "button", class: "tree-toggle-btn", "aria-label": t(open ? "catalog.collapse" : "catalog.expand"), "aria-expanded": String(open),
      onclick: () => { if (!state.expanded.delete(item.key)) state.expanded.add(item.key); renderTree(); } }, open ? "▾" : "▸");
    const dbSummary = isDb ? (item.summary || {}) : null;
    const headerBadges = isDb ? el("span", { class: "tree-db-badges" },
      dbSummary.mode === "all" && badge(t("catalog.allDiscovered"), "success"),
      dbSummary.mode === "partial" && badge(t("catalog.partialSnapshot"), "neutral"),
      (dbSummary.closed_folders || []).length > 0 && badge(t("catalog.summaryClosed", { count: dbSummary.closed_folders.length }), "warning"),
      (dbSummary.failed_folders || []).length > 0 && badge(t("catalog.summaryFailed", { count: dbSummary.failed_folders.length }), "danger"),
      (dbSummary.pending_folders || 0) > 0 && badge(t("catalog.draftPending", { count: dbSummary.pending_folders }), "info"))
      : el("span", { class: "tree-db-badges" },
          (item.changes || []).map((c) => badge(t(`change.${c}`), c === "added" ? "info" : "warning")),
          (!item.children || !item.children.length) && badge(t("catalog.emptyFolder"), "neutral"));
    return el("div", { class: isDb ? "tree-db-node" : "tree-folder" },
      el("div", { class: isDb ? "tree-db-header" : "tree-cat-header" }, toggle,
        el("label", { class: "tree-check-label" }, box, isDb ? el("span", {}, nameOf(item)) : raw(item.name)),
        headerBadges,
        el("span", { class: "muted-meta tabular" }, `${chosen} / ${keys.length}`)),
      open && el("div", { class: "tree-children" }, item.children.map((child) => treeNode(child, known))));
  }

  // 完整性的标签 / the label for completeness
  const completeBadge = (status) => badge(t(`complete.${status || "none"}`), { complete: "success", unknown: "warning", incomplete: "danger", failed: "danger" }[status] || "neutral");

  // 读取已保存的方案 / load the saved plans
  async function loadPlans() {
    state.plans = await api.plans();
    renderPlans();
  }

  // 显示已保存的方案 / show the saved plans
  function renderPlans() {
    fill("saved-plans-list", state.plans.length ? state.plans.map((plan) => el("div", { class: "plan-card" },
      el("div", { class: "plan-card-top" }, el("span", { class: "plan-card-title" }, plan.name), badge(`${plan.tables.length} ${t("common.tablesUnit")}`, "neutral")),
      plan.missing.length > 0 && el("div", { class: "plan-card-meta text-warning" }, t("catalog.planMissing", { count: plan.missing.length })),
      el("div", { class: "btn-group" }, button(t("catalog.loadPlanBtn"), () => loadPlan(plan)),
        button(t("catalog.runPlanBtn"), () => checkPlan(plan, state.mode)), deleteButton(() => removePlan(plan))))) : el("div", { class: "log-empty" }, t("catalog.noPlans")));
    const loaded = state.plans.find((plan) => plan.plan_id === state.loadedPlan);
    $("btn-update-plan").hidden = !loaded;
    if (loaded) text("btn-update-plan", t("catalog.updatePlan", { name: loaded.name }));
  }

  // 把方案里的表勾选上 / choose the tables of a plan
  function loadPlan(plan) {
    state.selected = new Set(plan.tables);
    state.planName = plan.name;
    state.loadedPlan = plan.plan_id;
    renderCatalog();
    toast(t("catalog.planLoadedToast", { name: plan.name }), "success");
  }

  // 方案名称，没起名的用默认名 / the name of a plan or the default name
  const planTitle = () => state.planName.trim() || t("catalog.defaultPlanName");

  // 存成新方案，或保存到原来的方案 / save a new plan or change an old one
  async function savePlan(planId) {
    if (!state.selected.size) return toast(t("catalog.noSelectionError"), "warning");
    const tables = [...state.selected];
    const plan = await attempt(() => (planId ? api.updatePlan(planId, planTitle(), tables) : api.createPlan(planTitle(), tables)));
    if (!plan) return undefined;
    state.loadedPlan = plan.plan_id;
    toast(t("catalog.planSavedToast", { name: plan.name }), "success");
    return attempt(loadPlans);
  }

  // 删除方案，不删除表 / delete a plan, never a table
  async function removePlan(plan) {
    if (await attempt(() => api.deletePlan(plan.plan_id))) toast(t("catalog.planDeletedToast"));
    return attempt(loadPlans);
  }

  /* ---------- 采集前确认 / the check before a task ---------- */

  // 预检只看本机文件。确认时交回同一个编号，所以点几次都只有一个任务
  // The check only looks at local files. Confirming sends back its id, so several clicks still make one task
  async function openPreflight(choice) {
    const data = await attempt(() => api.preflight(choice));
    if (!data) return;
    Object.assign(state, { preflight: data, preflightChoice: choice, preflightSubmitting: false, refreshConfirmed: false });
    renderPreflight();
    $("pf-body").scrollTop = 0; // 每次都从最上面看起 / always start at the top
    $("btn-preflight-cancel").focus();
  }

  // 预检现在勾选的表 / check the chosen tables
  function checkSelection() {
    if (!state.selected.size) return toast(t("catalog.noSelectionError"), "warning");
    return openPreflight({ selection: { tables: [...state.selected] }, mode: state.mode, name: state.planName.trim() || undefined });
  }

  // 预检一个方案 / check a plan
  const checkPlan = (plan, mode) => openPreflight({ selection: { tables: plan.tables }, mode, name: plan.name });

  // 关掉预检窗口 / close the window
  function closePreflight(cancelled) {
    state.preflight = null;
    renderPreflight();
    if (cancelled) toast(t("preflight.cancelledToast"));
  }

  // 显示预检结果 / show what the task would do
  function renderPreflight() {
    const d = state.preflight;
    $("preflight-modal").hidden = !d;
    if (!d) return;
    const again = d.mode === "refresh";
    text("preflight-modal-title", t(d.retry ? "preflight.retryTitle" : "preflight.title"));
    $("pf-retry-note").hidden = !d.retry;
    text("pf-retry-note", t("preflight.retryNote", { id: d.retry }));
    text("pf-plan-name", d.name || t("catalog.defaultPlanName"));
    text("pf-mode-label", t(`mode.${d.mode}`));
    text("pf-db-count", d.databases);
    text("pf-table-count", d.total);
    text("pf-reusable-count", d.reusable);
    text("pf-network-count", d.network);
    text("pf-unknown-count", d.unknown);
    text("pf-sum-check", t("preflight.sumCheck", d));
    $("pf-unknown-note").hidden = !d.unknown;
    text("pf-list-title", t("preflight.tableList", d));
    const kinds = { reusable: ["preflight.reusable", "success"], network: ["preflight.needsNetwork", "info"], unknown: ["preflight.unknown", "warning"] };
    fill("pf-table-list", d.tables.map((x) => el("li", {}, badge(t(kinds[x.kind][0]), kinds[x.kind][1]), " ", raw(x.path), x.damaged ? el("p", { class: "muted-meta" }, i18n.reason(x.damaged)) : null)));
    $("pf-refresh-row").hidden = !again;
    $("pf-refresh-confirm").checked = state.refreshConfirmed;
    text("pf-refresh-text", t("preflight.confirmRefresh", d));
    $("pf-confirm-hint").hidden = !again || state.refreshConfirmed;
    $("btn-preflight-confirm").disabled = state.preflightSubmitting || (again && !state.refreshConfirmed);
    text("btn-preflight-confirm", t(state.preflightSubmitting ? "preflight.submitting" : "preflight.confirm"));
  }

  // 确认后建立任务，连点几次只建一个 / make the task, several clicks make only one
  async function confirmPreflight() {
    const d = state.preflight;
    if (!d || state.preflightSubmitting) return;
    state.preflightSubmitting = true;
    renderPreflight();
    const answer = await attempt(() => api.createTask(d.preview_id, state.refreshConfirmed));
    state.preflightSubmitting = false;
    if (!answer) return renderPreflight();
    closePreflight(false);
    if (await isStopped()) toast(t("tasks.toastHeld"), "warning");
    else toast(t(d.retry ? "tasks.toastRetried" : "tasks.toastCreated", { id: answer.task_id }), "success");
    return openTask(answer.task_id);
  }

  /* ---------- 3. 任务 / tasks ---------- */

  const TASK_COLORS = { waiting: "neutral", running: "info", paused: "warning", stopped: "neutral", interrupted: "danger", finished: "success", completed: "success", partial_failed: "danger", failed: "danger" };
  // 任务状态的标签 / the label for the status of a task
  const taskBadge = (status) => badge(t(`taskStatus.${status}`), TASK_COLORS[status] || "neutral");
  // 做完但有失败的表，要能一眼看出来 / a finished task with failed tables must look different
  const shownStatus = (task) => (task.status === "finished" && task.failed ? "partial_failed" : task.status);

  // 换一个任务来看 / look at another task
  function chooseTask(taskId) {
    if (taskId === state.taskId) return;
    Object.assign(state, { taskId, task: null, logs: [] });
    remember(STORAGE.task, taskId);
  }

  // 打开任务页看这个任务 / open the task page with this task
  function openTask(taskId) {
    chooseTask(taskId);
    return navigate("tasks");
  }

  let taskLoading = null; // 同一时间只取一次，日志才不会重复 / one at a time, so no log line comes twice
  function loadTasks() {
    taskLoading = taskLoading || fetchTasks().finally(() => { taskLoading = null; });
    return taskLoading;
  }

  // 真正去读取，由 loadTasks 调用 / does the loading for loadTasks
  async function fetchTasks() {
    state.tasks = await api.tasks();
    if (!state.taskId && state.tasks.length) chooseTask(state.tasks[0].id);
    const taskId = state.taskId;
    if (taskId) {
      try {
        const task = await api.task(taskId);
        // 日志一次最多给 1000 行，取到没有为止 / at most 1000 lines come at once, ask until there are no more
        let lines = [];
        do {
          const last = lines.length ? lines[lines.length - 1] : state.logs[state.logs.length - 1];
          lines = await api.taskLogs(taskId, last ? last.id : 0);
          if (taskId !== state.taskId) return; // 期间换了任务 / another task was chosen meanwhile
          state.logs = state.logs.concat(lines).slice(-LOG_LINES);
        } while (lines.length === 1000);
        state.task = task;
      } catch (error) {
        if (error.code !== "UNKNOWN_TASK") throw error;
        // 换了数据文件夹时，记住的任务可能不在了 / in another data folder the remembered task may not exist
        Object.assign(state, { taskId: null, task: null, logs: [] });
        remember(STORAGE.task, null);
      }
    }
    renderTasks();
  }

  // 显示任务页 / show the task page
  function renderTasks() {
    const task = state.task;
    const active = state.tasks.filter((x) => ACTIVE.includes(x.status));
    $("nav-task-badge").hidden = !active.length;
    text("nav-task-badge", String(active.length));
    const picker = $("task-select");
    if (document.activeElement !== picker) {
      const listed = state.tasks.some((x) => x.id === state.taskId) || !task ? state.tasks : [...state.tasks, task];
      picker.replaceChildren(...listed.map((x) => option(x.id, `${x.id} · ${x.name || t("common.unnamed")} · ${t(`taskStatus.${shownStatus(x)}`)}`)));
      picker.value = String(state.taskId || "");
    }
    text("task-id-display", task ? task.id : "—");
    const status = task ? shownStatus(task) : "idle";
    $("task-status-badge").className = `status-badge badge-${TASK_COLORS[status] || "neutral"}`;
    text("task-status-badge", t(`taskStatus.${status}`));
    text("task-plan-meta", task ? t("tasks.metaFormat", { plan: task.name || t("common.unnamed"), mode: t(task.refresh ? "mode.refresh" : "mode.fill"), total: task.total, requests: task.requests, source: t(`taskSource.${task.source}`) }) : t("tasks.noActiveTask"));
    $("task-reason").hidden = !(task && task.reason);
    text("task-reason-text", task && task.reason ? i18n.reason(task.reason) : "");
    const counts = task ? task.counts : { waiting: 0, running: 0, done: 0, reused: 0, failed: 0, stopped: 0 };
    Object.entries(counts).forEach(([name, n]) => text(`stat-${name}`, n));
    const total = task ? task.total : 0;
    text("task-sum", t("tasks.sum", { sum: Object.values(counts).reduce((a, b) => a + b, 0), total }));
    const percent = total ? Math.floor(((counts.done + counts.reused + counts.failed) / total) * 100) : 0;
    text("task-progress-percent", `${percent}%`);
    $("task-progress-fill").style.width = `${percent}%`;
    $("task-progress-bar").setAttribute("aria-valuenow", percent);
    // 正在处理哪一张表。刚好在两张表之间时，写下一张 / which table is being handled; between two tables, the next one
    const list = task && task.status === "running" ? task.tables : [];
    const current = list.find((x) => x.status === "running") || list.find((x) => x.status === "waiting");
    $("task-current").hidden = !current;
    fill("task-current", current ? [t("tasks.current", { position: current.position, total }), raw(current.path)] : []);
    // 任务在这些状态时才能操作 / possible only with these statuses
    const can = (...list) => Boolean(task) && list.includes(task.status);
    $("btn-task-pause").disabled = !can("waiting", "running");
    // 磁盘写满后，排队的任务也要用户点继续 / after the disk was full, a waiting task also needs this button
    $("btn-task-resume").disabled = !can("paused", "interrupted") && !(state.disk && can("waiting"));
    $("btn-task-stop").disabled = !can("waiting", "running", "paused", "interrupted");
    $("btn-task-retry").disabled = !can("waiting", "paused", "interrupted", "finished") || !counts.failed;
    renderTaskTables();
    renderLogs();
  }

  // 每张表的结果 / the result of every table
  function renderTaskTables() {
    const task = state.task;
    const colors = { running: "info", done: "success", reused: "success", failed: "danger" };
    const rows = (task ? task.tables : []).filter((x) => !state.onlyFailed || x.status === "failed");
    const heads = ["tasks.colTable", "tasks.colStatus", "tasks.colComplete", "tasks.colRequests", "tasks.colTime", "tasks.colReason"];
    const canRetry = task && !["running", "stopped"].includes(task.status);
    fill("task-tables", el("thead", {}, el("tr", {}, heads.map((key) => el("th", {}, t(key))))),
      el("tbody", {}, rows.length ? rows.map((x) => {
        const status = x.status === "waiting" && task.status === "stopped" ? "stopped" : x.status;
        const key = `${x.source}:${x.table_id}`;
        return el("tr", {}, el("td", {}, raw(x.path)), el("td", {}, badge(t(`tableStatus.${status}`), colors[status] || "neutral")),
          el("td", {}, x.complete ? completeBadge(x.complete) : "—"), el("td", { class: "tabular" }, String(x.requests)), el("td", { class: "tabular" }, when(x.finished_at)),
          el("td", {}, x.reason ? el("span", {}, i18n.reason(x.reason)) : "",
            (x.reason || "").startsWith("NotReplaced: The new version ") ? button(t("refused.open"), () => showTable(key)) : null,
            x.status === "failed" && canRetry ? button(t("tasks.retryOne"), () => openPreflight({ retry: task.id, selection: { tables: [key] } })) : null));
      }) : el("tr", {}, el("td", { colSpan: heads.length, class: "muted-meta" }, t("common.none")))));
  }

  // 任务日志，保留程序的原文 / the log, in the words of the program
  function renderLogs() {
    const panel = $("task-log-panel");
    // 用户往上翻看时，不跳到最下面 / do not jump while the user reads older lines
    const atEnd = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 40;
    const names = new Map((state.task ? state.task.tables : []).map((x) => [`${x.source}:${x.table_id}`, x.path.split(" / ").pop()]));
    text("task-log-count", t("tasks.logCountLabel", { count: state.logs.length }));
    panel.replaceChildren(...(state.logs.length ? state.logs.map((x) => el("div", { class: "log-entry" },
      el("span", { class: "log-time" }, when(x.time)), el("span", { class: `log-level lvl-${{ WARNING: "warn", ERROR: "error" }[x.level] || "info"}` }, x.level || "INFO"),
      raw(`${x.table_id && names.has(`${x.source}:${x.table_id}`) ? `[${names.get(`${x.source}:${x.table_id}`)}] ` : ""}${x.text.trim()}`))) : [el("div", { class: "log-empty" }, t("tasks.logEmpty"))]));
    if (atEnd) panel.scrollTop = panel.scrollHeight;
  }

  // 暂停、继续或停止现在的任务 / pause, continue or stop this task
  async function control(action, message, kind) {
    if (!state.task) return;
    const { id } = state.task;
    if (await attempt(() => api.controlTask(id, action))) {
      // 全部停下时，任务只是回到队伍里 / after a stop the task only goes back into the line
      const held = action === "continue" && await isStopped();
      toast(t(held ? "tasks.toastHeld" : message), held ? "warning" : kind);
    }
    await attempt(loadTasks);
  }

  // 现在是不是全部停下了，重新问一次后端 / has everything stopped? ask the backend again
  async function isStopped() {
    await attempt(loadBlock);
    return Boolean(state.block);
  }

  // 网站限制访问后全部采集都停下，只有点“继续采集”才恢复 / after the website refused us everything waits for this button
  async function loadBlock() {
    [state.block, state.disk] = await Promise.all([api.block(), api.disk()]);
    renderBlock();
  }

  // 显示为什么全部停下；同时存在两种停下时，清楚区分两个按钮的作用
  // show why everything stopped; when both stops exist, clearly distinguish the two buttons
  function renderBlock() {
    const both = Boolean(state.block && state.disk);
    $("disk-banner").hidden = !state.disk;
    if (state.disk) {
      text("disk-reason", t("disk.reason", { time: when(state.disk.time) }));
      text("disk-help", t(both ? "disk.helpBoth" : "disk.help"));
      text("btn-disk-resume", t(both ? "disk.resumeOnly" : "block.resume"));
    }
    const b = state.block;
    $("block-banner").hidden = !b;
    if (!b) return;
    text("block-reason", t(`block.${b.kind}`, { status: b.status, time: when(b.time) }));
    text("block-waiting", t("block.waiting", { count: b.waiting }));
    text("block-help", t(both ? "block.helpBoth" : "block.help"));
    text("btn-block-resume", t(both ? "block.resumeBoth" : "block.resume"));
  }

  // 用户明确说可以继续；只解除一处时按真实结果提示，不可误报已恢复采集
  // the user says go on; show a truthful toast if another stop still holds
  const resumeAll = () => goOn("btn-block-resume", state.block, api.resume);
  const resumeDisk = () => goOn("btn-disk-resume", state.disk, api.resumeDisk);

  async function goOn(name, stop, ask) {
    const node = $(name);
    if (!stop || node.disabled) return;
    const hadBoth = Boolean(state.block && state.disk);
    node.disabled = true; // 连点几次只算一次 / several clicks count once
    const answer = await attempt(() => ask(stop.time));
    node.disabled = false;
    await attempt(loadBlock);
    await attempt(loadTasks);
    if (!answer || !answer.resumed) return;
    if (name === "btn-disk-resume") {
      toast(t(state.block ? "disk.resumedOnlyToast" : "block.toast"), state.block ? "warning" : "success");
    } else if (state.disk) {
      toast(t("block.resumedOnlyToast"), "warning");
    } else if (!state.block) {
      toast(t(hadBoth ? "block.toastBoth" : "block.toast"), "success");
    }
  }

  // 每 2 秒看一次有没有停下。不在任务页、也没有任务在运行时，不读取任务
  // look every 2 seconds if everything has stopped; tasks are only read on their page or while one runs
  async function poll() {
    try {
      await loadBlock();
      const busy = state.tasks.some((x) => ACTIVE.includes(x.status));
      if (state.route === "tasks" || busy) {
        await loadTasks();
        if (busy && state.route === "overview") await loadOverview();
      }
      // 目录仍处于刷新失败/旧缓存状态时，轮询不得将其误标回“后端已连接”
      // Do not falsely flip topbar back to connected while catalog refresh is still stale/failed
      if (!state.catalogStale) setOnline(true);
    } catch (error) {
      if (error && error.code === "NETWORK") setOnline(false);
      else console.error(error);
    }
    setTimeout(poll, POLL_MS);
  }

  /* ---------- 4. 原始数据 / original tables ---------- */

  // 读取有数据的表 / load the tables that have data
  async function loadRaw() {
    state.saved = await api.savedTables();
    if (!state.saved.some((x) => x.key === state.tableKey)) state.tableKey = state.saved.length ? state.saved[0].key : null;
    renderTablePicker();
    if (state.tableKey) await loadVersions();
  }

  // 选表的下拉框 / the list of tables
  function renderTablePicker() {
    if (!state.saved) return;
    $("raw-empty").hidden = state.saved.length > 0;
    $("raw-content").hidden = !state.saved.length;
    const words = state.tableSearch.trim().toLowerCase();
    const found = state.saved.filter((x) => x.key === state.tableKey || x.path.toLowerCase().includes(words));
    const groups = new Map();
    found.forEach((x) => { const db = x.key.split(":")[0]; groups.set(db, [...(groups.get(db) || []), x]); });
    fill("raw-table-select", [...groups].map(([db, list]) => el("optgroup", { label: t(`catalog.dbLabel.${db}`) },
      list.map((x) => option(x.key, x.path.split(" / ").slice(1).join(" / ") + (x.gone ? t("raw.gone") : ""))))));
    $("raw-table-select").value = state.tableKey;
  }

  // 读取这张表的全部版本 / load all versions of this table
  async function loadVersions() {
    const key = state.tableKey;
    state.rawLoading = true; // 第一次打开这一页时也要算正在读取 / also when this page is opened for the first time
    try {
      await showVersions();
    } catch (error) {
      if (key === state.tableKey && !state.preview) state.viewProblem = error; // 写在表格的位置，提示消失后还看得到 / stays at the place of the table
      throw error;
    } finally {
      // 没有可用版本或出错时，也不能一直显示“读取中” / also stop saying "loading" after an error or without a good version
      if (state.rawLoading && key === state.tableKey) {
        state.rawLoading = false;
        renderView();
      }
    }
  }

  // 换表或换版本：先清掉旧内容，读完才能筛选，免得用旧表的选项筛选新表
  // another table or version: clear the old content first, so nobody filters the new table with the choices of the old one
  function clearTable(changes) {
    Object.assign(state, { typing: false, page: 1, changes: null, compareWith: null, preview: null, grid: null, filter: { ...NO_FILTER }, rawLoading: true, refused: null, accepting: false, viewProblem: null }, changes);
    renderView();
    renderRefused();
  }

  // 换表或换版本，然后读取 / another table or version, then load it
  function openTable(changes) {
    clearTable(changes);
    return attempt(loadVersions);
  }

  // 从任务页打开这张表的原始数据 / open this table from the task page
  function showTable(key) {
    clearTable({ tableKey: key, version: null });
    return navigate("raw");
  }

  // 显示这张表的版本列表和现在看的版本 / show the versions of this table and the one that is open
  async function showVersions() {
    const key = state.tableKey;
    const versions = await api.versions(key);
    if (key !== state.tableKey) return;
    state.versions = versions;
    const good = versions.filter((v) => v.finished);
    if (!good.some((v) => v.version === state.version)) {
      Object.assign(state, { version: good.length ? good[0].version : null, filter: { ...NO_FILTER }, page: 1, preview: null, grid: null });
    }
    const others = good.filter((v) => v.version !== state.version);
    if (!others.some((v) => v.version === state.compareWith)) state.compareWith = others.length ? others[0].version : null;
    state.changes = null;
    renderVersions();
    if (state.version) await loadView();
    else renderView();
    await loadRefused(null, 1);
  }

  // 版本用抓取时间表示 / a version is shown by its time
  const versionName = (v) => (v.version === "old" ? t("common.oldFile") : when(v.fetched_at));

  // 选版本的下拉框 / the list of versions
  function renderVersions() {
    fill("raw-version-select", state.versions.map((v) => option(v.version, `${versionName(v)} · ${v.finished ? t(`complete.${v.status}`) : t(state.refused && state.refused.new.version === v.version ? "refused.version" : "raw.notFinished")}`, { disabled: !v.finished })));
    $("raw-version-select").value = state.version || "";
    const others = state.versions.filter((v) => v.finished && v.version !== state.version);
    fill("compare-select", others.map((v) => option(v.version, versionName(v))));
    $("compare-select").value = state.compareWith || "";
    $("compare-controls").hidden = !others.length;
    renderChanges();
  }

  let viewNumber = 0; // 只显示最后一次请求的结果 / only the answer to the last request is shown
  async function loadView() {
    viewNumber += 1;
    const mine = viewNumber;
    const { tableKey: key, version, filter, view } = state;
    const choice = { version, page: state.page, indicators: filter.indicator ? [filter.indicator] : null, keyword: filter.keyword || null };
    const periods = state.preview ? periodsBetween(filter.from, filter.to) : null;
    const areas = view === "grid" ? filter.areas.slice(0, 1) : filter.areas; // 原表一次只看一个地区 / the table shows one area at a time
    // 逐个数值的结果里有全部筛选选项和行数，原表视图也要用 / it also gives the choices of all filters and the number of values
    const preview = await api.preview(key, { ...choice, areas: areas.length ? areas : null, periods, page: view === "rows" ? state.page : 1, page_size: view === "rows" ? 50 : 1 });
    const grid = view === "grid" ? await api.grid(key, { ...choice, area: areas[0] || null, periods }) : null;
    if (mine !== viewNumber) return;
    Object.assign(state, { preview, grid, rawLoading: false, viewProblem: null });
    renderView();
  }

  // 两个期间之间的全部期间，顺序和网站一样，先选后选都可以 / all periods between two, in the order of the website
  function periodsBetween(from, to) {
    const codes = state.preview.available_periods.map((p) => p.code);
    if (!from && !to) return null;
    const [a, b] = [from ? codes.indexOf(from) : null, to ? codes.indexOf(to) : null];
    const newestFirst = codes.length > 1 && codes[0] > codes[codes.length - 1];
    const start = a === null ? (newestFirst ? codes.length - 1 : 0) : a;
    const end = b === null ? (newestFirst ? 0 : codes.length - 1) : b;
    return codes.slice(Math.min(start, end), Math.max(start, end) + 1);
  }

  // 显示原始数据页 / show the page with the original data
  function renderView() {
    const { preview: d, grid, filter } = state;
    const version = state.versions.find((v) => v.version === state.version);
    $("raw-view-select").value = state.view;
    if (!state.typing) $("raw-filter-input").value = filter.keyword; // 正在输入时不能改掉新打的字 / never replace what is being typed
    // 填一个筛选下拉框 / fill the list of a filter
    const picker = (id, list, value, key) => {
      fill(id, option("", t("common.all")), list.map((x) => option(x[key], x.name || x[key])));
      $(id).value = value;
    };
    picker("raw-area-select", d ? d.available_areas : [], state.view === "grid" && grid ? grid.area || "" : "", "code");
    picker("raw-from-select", d ? d.available_periods : [], filter.from, "code");
    picker("raw-to-select", d ? d.available_periods : [], filter.to, "code");
    picker("raw-indicator-select", d ? d.available_indicators : [], filter.indicator, "id");
    $("raw-area-select").options[0].disabled = state.view === "grid";
    // 逐个数值可以同时看几个地区，选一个加一个 / the list of values can show several areas, every choice adds one
    if (state.view === "rows" && filter.areas.length) $("raw-area-select").options[0].textContent = t("raw.addArea");
    // 地区编号换成名称 / the name of an area code
    const areaName = (code) => ((d && d.available_areas.find((x) => x.code === code)) || {}).name || code;
    fill("raw-area-chosen", state.view === "rows" ? filter.areas.map((code) =>
      button(`${areaName(code)} ×`, () => setFilter({ areas: filter.areas.filter((x) => x !== code) }), { title: t("raw.removeArea") })) : []);
    ["raw-area-select", "raw-from-select", "raw-to-select", "raw-indicator-select"].forEach((id) => { $(id).disabled = state.rawLoading || !d; });
    text("raw-meta-name", d ? d.table_name : "—");
    text("raw-meta-source", d ? d.source.path : "—");
    text("raw-meta-saved-at", d ? when(d.source.fetched_at) : "—");
    fill("raw-meta-complete", version ? completeBadge(version.status) : "—");
    // 没有的格子分三种，和完整性检查、验收报告的说法一样 / three kinds of cells that are not there, as in the check and the report
    text("raw-meta-not-offered", version ? String(version.not_offered) : "—");
    text("raw-meta-outside", version ? String(version.outside) : "—");
    text("raw-meta-missing", version ? String(version.missing) : "—");
    const accepted = version && version.accepted;
    fill("raw-reasons", (version ? version.reasons : []).map((x) => el("li", {}, i18n.reason(x))),
      accepted ? el("li", {}, t("refused.accepted", { ...accepted, time: when(accepted.time) })) : []);
    const notes = d ? [d.annotations.table, ...d.annotations.indicators.map((x) => `${x.name.trim()}：${x.notes.join("\n")}`)].filter(Boolean) : [];
    fill("raw-notes", notes.length ? notes.map((x) => el("p", { class: "note" }, x)) : t("raw.noNotes"));
    if (state.view === "grid") renderGrid();
    else renderRows();
  }

  /* 内容变少、没有换上的新版本：只有用户看过清单并确认，才会换上
     a new version that was not used because it has less: only the user can accept it, after seeing the list */

  // 读取清单的一页。最新的版本已经抓完时没有这种版本 / load one page of the list; if the newest version is finished there is none
  async function loadRefused(kind, page) {
    const key = state.tableKey;
    const waiting = state.versions.length > 0 && !state.versions[0].finished;
    state.comparing = waiting; // 大表要核对几秒 / a large table needs some seconds
    renderRefusedNote();
    let refused = null;
    try {
      if (waiting) refused = await api.refused(key, kind, page);
    } finally {
      if (key === state.tableKey) {
        state.comparing = false;
        renderRefusedNote();
      }
    }
    if (key !== state.tableKey) return;
    // 清单变了就要重新看，再点确认 / another list has to be seen and confirmed again
    if (!refused || !state.refused || refused.stamp !== state.refused.stamp) state.accepting = false;
    state.refused = refused;
    renderVersions();
    renderRefused();
  }

  // 说明正在核对，或正在切换 / say that it is comparing or switching
  function renderRefusedNote() {
    $("refused-loading").hidden = !state.comparing && !state.switching;
    text("refused-loading", t(state.switching ? "refused.switching" : "refused.loading"));
  }

  // 显示缺哪些期间、指标、地区和每一格 / show which periods, indicators, areas and cells are missing
  function renderRefused() {
    const r = state.refused;
    renderRefusedNote();
    ["btn-refused-accept", "btn-refused-cancel", "btn-refused-confirm"].forEach((id) => { $(id).disabled = state.switching; });
    $("refused-card").hidden = !r;
    if (!r) return;
    const { gone, emptied, unknown } = r.counts;
    text("refused-about", t("refused.about", { old: when(r.old.fetched_at), new: when(r.new.fetched_at) }));
    const more = unknown ? t("refused.countUnknown", { unknown }) : "";
    text("refused-counts", t("refused.counts", { gone, emptied, total: gone + emptied }) + more);
    text("refused-not-known", r.not_known ? t("refused.notKnown", { count: r.not_known }) : "");
    ["periods", "indicators", "areas"].forEach((name) => {
      text(`refused-${name}-title`, t(`refused.${name}`, { count: r.groups[name].length, whole: r.gone_periods.length }));
      text(`refused-${name}`, r.groups[name].map(([label, count]) => `${label || t("refused.noArea")} (${count})`).join("、"));
    });
    fill("refused-kind", ["gone", "emptied", "unknown"].filter((k) => r.counts[k] || k === r.kind).map((k) => option(k, t(`refused.kind.${k}`, { count: r.counts[k] }))));
    $("refused-kind").value = r.kind;
    const heads = r.kind === "unknown" ? ["raw.colIndicator", "raw.colPeriod", "refused.colAreas", "refused.colReason"] : ["raw.colIndicator", "raw.colRegion", "raw.colPeriod", "raw.before", "raw.after"];
    const plain = (x) => el("td", { "data-raw-source": "true" }, x);
    const value = (x) => (x === "" || x === null ? el("td", { class: "cell-none" }, t("raw.emptyValue")) : plain(String(x)));
    fill("refused-table", el("thead", {}, el("tr", {}, heads.map((key) => el("th", {}, t(key))))), el("tbody", {}, r.rows.map((x) => el("tr", {}, plain(x.indicator),
      r.kind === "unknown" ? [plain(x.period), el("td", {}, String(x.areas)), el("td", {}, i18n.reason(x.reason))]
        : [plain(x.area || t("refused.noArea")), plain(x.period), value(x.before), r.kind === "gone" ? el("td", { class: "cell-none" }, t("refused.noCell")) : value(x.now)]))));
    text("refused-page", t("raw.pageInfo", { page: r.total_pages ? r.page : 0, pages: r.total_pages }));
    $("btn-refused-prev").disabled = r.page <= 1;
    $("btn-refused-next").disabled = r.page >= r.total_pages;
    $("refused-problem").hidden = !r.problem;
    if (r.problem) text("refused-problem", t("refused.problem", { reason: i18n.reason(r.problem) }));
    $("btn-refused-accept").hidden = Boolean(r.problem) || state.accepting;
    $("refused-confirm").hidden = !state.accepting;
    text("refused-confirm-text", t("refused.confirmText", { gone, emptied, more, old: when(r.old.fetched_at), new: when(r.new.fetched_at) }));
  }

  // 打开或关上确认框 / open or close the question
  function askToAccept(open) {
    if (state.switching) return;
    state.accepting = open;
    renderRefused();
    $(open ? "btn-refused-cancel" : "btn-refused-accept").focus();
  }

  // 问后端现在用的是哪个版本，还在换就等它换完，返回 { version }。后端回答了、但说不清时返回 { problem }，例如版本记录坏了。
  // 一直连不上时返回 {}，表示不知道
  // ask which version is in use now, wait while the switch is still running, and return { version }. If the backend answers but cannot tell,
  // for example because the list of versions is damaged, return { problem }. {} means that the backend does not answer
  async function askInUse(key) {
    for (let failed = 0; failed < 15;) {
      try {
        const now = await api.inUse(key);
        setOnline(true);
        if (!now.switching) return { version: now.version };
      } catch (error) {
        if (!error || error.code !== "NETWORK") return { problem: errorText(error || {}) };
        setOnline(false);
        failed += 1;
      }
      await new Promise((done) => { setTimeout(done, POLL_MS); });
    }
    return {};
  }

  // 用户确认接受。后端会重新核对，清单变了就不接受。不管成功、失败还是断线，最后都以后端说的“正在用的版本”为准
  // the user accepts; the backend checks everything again. After success, failure or a lost connection the page asks which version is in use, it never guesses
  async function acceptRefused() {
    const [r, key] = [state.refused, state.tableKey];
    if (!r || !state.accepting || state.switching) return;
    const table = tableName(key);
    state.switching = true; // 从现在起不能取消，也不能再点 / from now on nothing can be cancelled or clicked again
    renderRefused();
    let problem = null;
    try {
      await api.accept(key, { old: r.old.version, new: r.new.version, stamp: r.stamp, confirm: true });
    } catch (error) {
      if (!error || !error.code) console.error(error);
      problem = error || {};
    }
    const { version, problem: unclear } = await askInUse(key);
    const used = version === r.new.version;
    // 另一个页面可能刚好换成了同一个版本：已经换上，就不再说“没有换上” / another page may have switched to the same version: then do not say that it failed
    if (problem && !used) toast(errorWithTable(problem), "danger");
    state.switching = false;
    if (key === state.tableKey) state.accepting = false;
    renderRefused();
    const time = when(used ? r.new.fetched_at : r.old.fetched_at);
    if (unclear !== undefined) toast(t("refused.unclearNow", { table, reason: unclear }), "danger");
    else if (version === undefined) toast(t("refused.unknownNow", { table }), "danger");
    else if (used) toast(t("refused.toast", { table, time }), "success");
    else toast(version === r.old.version ? t("refused.notSwitched", { table, time }) : t("refused.otherVersion", { table, version }), "danger");
    if (key === state.tableKey && version !== undefined) await openTable(used ? { version: null } : {});
  }

  // null：响应里没有这一格；空白：网站给了空值 / null: no such cell in the response; blank: the website sent an empty value
  function cell(value) {
    if (value === null || value === undefined) return el("td", { class: "tabular cell-none" }, state.preview ? t("raw.notGiven") : "");
    if (value === "") return el("td", { class: "tabular cell-none" }, t("raw.emptyValue"));
    return el("td", { class: "tabular", "data-raw-source": "true" }, value);
  }

  // 表格是空的时候写明原因：还在读、版本打不开，或者没有符合条件的 / why the table is empty: still loading, the version cannot be opened, or nothing matches
  function emptyText() {
    if (state.rawLoading) return t("common.loading");
    if (state.viewProblem) return t("raw.cannotOpen", { reason: errorText(state.viewProblem) });
    return t("raw.noRows");
  }

  // 画出表格和页码 / draw the table and the page number
  function renderTableRows(heads, rows, pages, info) {
    fill("raw-data-table", el("thead", {}, el("tr", {}, heads)), el("tbody", {}, rows.length ? rows : el("tr", {}, el("td", { colSpan: heads.length, class: "muted-meta" }, emptyText()))));
    text("raw-pagination-info", [t("raw.pageInfo", { page: pages ? state.page : 0, pages }), ...info].join(" · "));
    $("btn-raw-prev").disabled = state.page <= 1;
    $("btn-raw-next").disabled = state.page >= pages;
  }

  // 命中几个，共几个 / how many match, how many there are
  const countInfo = () => t("raw.countInfo", { found: state.preview.filtered_rows, total: state.preview.total_rows });

  // 原表视图：一行一个指标 / the original table, one row for each indicator
  function renderGrid() {
    const g = state.grid;
    if (!g) return renderTableRows([], [], 0, []);
    const heads = [el("th", {}, t("raw.colIndicator")), el("th", {}, t("raw.colUnit")), ...g.periods.map((p) => el("th", { class: "tabular", "data-raw-source": "true" }, p.name || p.code))];
    const rows = g.rows.map((r) => el("tr", {}, el("td", { "data-raw-source": "true" }, r.name), el("td", { "data-raw-source": "true" }, r.unit || ""), r.cells.map(cell)));
    return renderTableRows(heads, rows, g.total_pages, [t("raw.gridInfo", { found: g.found, rows: g.rows.length, total: g.total_cells }), g.empty_periods ? t("raw.emptyPeriods", { count: g.empty_periods }) : null].filter(Boolean));
  }

  // 逐个数值视图：一行一个数值 / one row for each value
  function renderRows() {
    const d = state.preview;
    const heads = ["raw.colIndicator", "raw.colRegion", "raw.colPeriod", "raw.colValue", "raw.colUnit"].map((key) => el("th", {}, t(key)));
    const rows = (d ? d.rows : []).map((r) => el("tr", {}, [r.indicator_name, r.area_name, r.period_name].map((x) => el("td", { "data-raw-source": "true" }, x || "—")), cell(r.value), el("td", { "data-raw-source": "true" }, r.unit || "")));
    return renderTableRows(heads, rows, d ? d.total_pages : 0, d ? [countInfo()] : []);
  }

  // 改筛选条件并回到第一页 / change a filter and go to page 1
  function setFilter(changes) {
    Object.assign(state.filter, changes);
    state.page = 1;
    return attempt(loadView);
  }

  // 翻页 / another page
  function turnPage(step) {
    state.page += step;
    return attempt(loadView);
  }

  // 比较两个版本，旧的在前 / compare two versions, the older one first
  async function compareVersions() {
    const [a, b] = [state.compareWith, state.version];
    // 版本的抓取时间 / the time of a version
    const time = (name) => state.versions.find((v) => v.version === name).fetched_at || "";
    const pair = time(a) <= time(b) ? [a, b] : [b, a];
    const changes = await attempt(() => api.versionChanges(state.tableKey, ...pair));
    if (changes) state.changes = changes;
    renderChanges();
  }

  // 显示两个版本的差别 / show what is different
  function renderChanges() {
    const c = state.changes;
    const several = state.versions.filter((v) => v.finished).length > 1;
    if (!c) return fill("compare-result", several ? [] : el("div", { class: "log-empty" }, t("raw.compareNone")));
    const heads = ["raw.colIndicator", "raw.colRegion", "raw.colPeriod", "raw.before", "raw.after"].map((key) => el("th", {}, t(key)));
    const colors = { added: "info", removed: "danger", revised: "warning" };
    const values = { added: (x) => ["—", x.value], removed: (x) => [x.value, "—"], revised: (x) => [x.old_value, x.new_value] };
    const rows = Object.keys(colors).flatMap((kind) => c[kind].map((x) => el("tr", {}, el("td", {}, badge(t(`raw.${kind}`), colors[kind])),
      [x.indicator, x.area, x.period, ...values[kind](x)].map((v) => el("td", { "data-raw-source": "true" }, v === "" ? t("raw.emptyValue") : String(v))))));
    return fill("compare-result", el("p", {}, t("raw.compareTimes", { old: when(c.old.fetched_at), new: when(c.new.fetched_at) })), el("p", {}, el("strong", {}, t("raw.compareSummary", c.summary))),
      rows.length ? el("div", { class: "table-wrap task-tables" }, el("table", { class: "data-table" }, el("thead", {}, el("tr", {}, el("th", {}), heads)), el("tbody", {}, rows))) : "",
      Object.keys(colors).some((kind) => c.summary[kind] > c.listed) ? el("p", { class: "muted-meta" }, t("raw.compareLimit", { count: c.listed })) : "");
  }

  /* ---------- 5. 定时更新 / schedules ---------- */

  // 两位数：3 -> 03 / two digits: 3 -> 03
  const two = (n) => String(n).padStart(2, "0");

  // 读取定时计划和目录变化 / load the schedules and the changes in the catalog
  async function loadSchedules() {
    const [schedules, plans, changes, catalogs] = await Promise.all([api.schedules(), api.plans(), api.catalogChanges(), api.savedCatalogs()]);
    Object.assign(state, { schedules, plans, catalogChanges: changes, catalogs });
    if (!state.schedule.plan_id && plans.length) state.schedule.plan_id = plans[0].plan_id;
    renderSchedules();
  }

  // 显示定时计划 / show the schedules
  function renderSchedules() {
    // 每周几或每月几日，几点 / the day and the time of a schedule
    const times = (s) => t(s.frequency === "weekly" ? "schedules.whenWeekly" : "schedules.whenMonthly", { day: s.frequency === "weekly" ? t(`weekdays.${s.day_of_week}`) : s.day_of_month, time: `${two(s.hour)}:${two(s.minute)}` });
    const colors = { started: "success", skipped: "warning", failed: "danger" };
    fill("schedules-list", state.schedules.length ? state.schedules.map((s) => el("div", { class: "plan-card" },
      el("div", { class: "plan-card-top" }, el("span", { class: "plan-card-title" }, s.name), badge(t(s.enabled ? "schedules.enabled" : "schedules.disabled"), s.enabled ? "success" : "neutral")),
      el("div", { class: "plan-card-meta" }, `${times(s)} · ${t(s.mode === "refresh" ? "schedules.modeRefresh" : "schedules.modeFill")} · ${s.plan_name || "—"}`),
      s.mode === "fill" && el("div", { class: "plan-card-meta" }, t("schedules.fillCard")),
      s.next_run_at && el("div", { class: "plan-card-meta" }, t("schedules.next", { time: s.next_run_at.slice(0, 16).replace("T", " "), zone: s.timezone })),
      el("div", { class: "plan-card-meta" }, s.last_run_at ? t("schedules.last", { time: when(s.last_run_at) }) : t("schedules.never"), " ", s.last_status && badge(t(`runStatus.${s.last_status}`), colors[s.last_status] || "neutral"),
        " ", s.last_task && taskBadge(shownStatus(s.last_task))),
      s.last_error && el("div", { class: "plan-card-meta" }, i18n.reason(s.last_error)),
      s.last_task && s.last_task.reason && el("div", { class: "plan-card-meta" }, i18n.reason(s.last_task.reason)),
      el("div", { class: "btn-group" }, s.last_task && button(t("schedules.openTask", { id: s.last_task.id }), () => openTask(s.last_task.id)),
        button(t("catalog.runPlanBtn"), () => { const plan = state.plans.find((p) => p.plan_id === s.plan_id); if (plan) checkPlan(plan, s.mode); }, { disabled: !s.plan_name }),
        button(t("common.edit"), () => editSchedule(s)), deleteButton(() => removeSchedule(s))))) : el("div", { class: "log-empty" }, t("schedules.none")));
    renderScheduleForm();
    renderCatalogChanges();
  }

  // 显示计划表单 / show the form of a schedule
  function renderScheduleForm() {
    const s = state.schedule;
    text("schedule-form-title", t(state.scheduleId ? "schedules.formEdit" : "schedules.formNew"));
    fill("sched-plan", state.plans.length ? state.plans.map((p) => option(p.plan_id, p.name)) : option("", t("schedules.noPlan")));
    const values = { "sched-name": s.name, "sched-plan": s.plan_id, "sched-frequency": s.frequency, "sched-weekday": s.day_of_week, "sched-monthday": s.day_of_month, "sched-time": s.time, "sched-mode": s.mode };
    Object.entries(values).forEach(([id, value]) => { if ($(id).value !== String(value)) $(id).value = value; });
    // 保存前说清楚会访问网站多少张表 / say how many tables will be fetched from the website before it is saved
    const plan = state.plans.find((p) => p.plan_id === s.plan_id);
    text("sched-mode-note", t(s.mode === "refresh" ? "schedules.refreshNote" : "schedules.fillNote", { count: plan ? plan.tables.length : 0 }));
    $("sched-enabled").checked = s.enabled;
    $("sched-weekday").parentElement.hidden = s.frequency !== "weekly";
    $("sched-monthday").parentElement.hidden = s.frequency !== "monthly";
    $("btn-save-schedule").disabled = !state.plans.length;
    $("btn-cancel-schedule").hidden = !state.scheduleId;
    $("schedules-dirty-badge").hidden = !state.scheduleDirty;
  }

  // 修改一个计划，或从空白开始 / change a schedule or start a new one
  function editSchedule(s) {
    state.scheduleId = s ? s.schedule_id : null;
    state.scheduleDirty = false;
    state.schedule = s ? { ...NEW_SCHEDULE, ...s, day_of_week: s.day_of_week === null ? 0 : s.day_of_week, day_of_month: s.day_of_month || 1, time: `${two(s.hour)}:${two(s.minute)}` }
      : { ...NEW_SCHEDULE, plan_id: state.plans.length ? state.plans[0].plan_id : "" };
    renderScheduleForm();
  }

  // 保存计划 / save the schedule
  async function saveSchedule() {
    const s = state.schedule;
    const [hour, minute] = s.time.split(":").map(Number);
    const weekly = s.frequency === "weekly";
    const values = { name: s.name, plan_id: s.plan_id, frequency: s.frequency, day_of_week: weekly ? Number(s.day_of_week) : null, day_of_month: weekly ? null : Number(s.day_of_month), hour, minute, mode: s.mode, enabled: s.enabled };
    // 新计划按这台电脑的时区运行 / a new schedule uses the time zone of this computer
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (!await attempt(() => (state.scheduleId ? api.updateSchedule(state.scheduleId, values) : api.createSchedule({ ...values, timezone: zone })))) return;
    toast(t("schedules.savedToast"), "success");
    editSchedule(null);
    await attempt(loadSchedules);
  }

  // 删除计划 / delete the schedule
  async function removeSchedule(s) {
    if (await attempt(() => api.deleteSchedule(s.schedule_id))) toast(t("schedules.deletedToast"));
    if (state.scheduleId === s.schedule_id) editSchedule(null);
    await attempt(loadSchedules);
  }

  // 显示目录的变化和影响的方案 / show the changes in the catalog and the plans they affect
  function renderCatalogChanges() {
    if (!state.catalogChanges) return;
    const colors = { added: "info", removed: "danger", "name changed": "warning", "paths changed": "warning" };
    // 没有变化时说明原因 / why there is nothing to show
    const nothing = (d) => t(!d.after ? "schedules.noCatalog" : !d.before ? "schedules.oneCatalog" : "schedules.noChanges");
    fill("schedules-diff-list", state.catalogChanges.map((d) => el("div", { class: "diff-item" },
      el("div", { class: "diff-item-head" }, el("strong", {}, t(`catalog.dbLabel.${d.code}`)), badge(d.changes.length ? String(d.changes.length) : nothing(d), d.changes.length ? "warning" : "neutral")),
      d.before && el("div", { class: "diff-item-desc" }, t("schedules.since", { before: d.before === "old" ? t("schedules.oldCatalog") : when(d.before), after: when(d.after) })),
      d.changes.map((c) => el("div", { class: "diff-item-desc" }, badge(t(`change.${c.what}`), colors[c.what] || "neutral"), " ", raw(c.text), " ",
        c.type === "table" && el("em", {}, c.plans.length ? t("schedules.affects", { plans: c.plans.join(", ") }) : t("schedules.notAffected")))))));
    fill("schedules-catalogs", state.catalogs.length ? state.catalogs.map((c) => el("div", { class: "history-item" },
      el("div", { class: "history-item-head" }, el("strong", {}, t(`catalog.dbLabel.${c.code}`)), el("span", { class: "muted-meta tabular" }, `${when(c.fetched_at)} · ${c.tables} ${t("common.tablesUnit")}`),
        button(t(state.openCatalog && state.openCatalog.file === c.file ? "catalog.collapse" : "common.view"), () => toggleCatalog(c.file))),
      state.openCatalog && state.openCatalog.file === c.file && el("ul", { class: "pf-table-list" }, state.openCatalog.tables.map((x) => el("li", {}, raw(x.path)))))) : el("div", { class: "log-empty" }, t("schedules.noCatalog")));
  }

  // 展开或收起一份旧目录 / open or close an older catalog
  async function toggleCatalog(file) {
    const isOpen = state.openCatalog && state.openCatalog.file === file;
    state.openCatalog = isOpen ? null : await attempt(() => api.savedCatalog(file)) || null;
    renderCatalogChanges();
  }

  /* ---------- 6. 设置 / settings ---------- */

  // [元素, 设置名, 类型] / [element, name of the setting, kind]
  const SETTINGS = [["setting-default-mode", "default_mode"], ["setting-storage-path", "storage_dir"], ["setting-interval-min", "request_interval_min", "number"], ["setting-interval-max", "request_interval_max", "number"],
    ["setting-retries", "max_retries", "number"], ["setting-log-to-file", "log_to_file", "checkbox"], ["setting-log-level", "log_level"]];

  // 读取设置 / load the settings
  async function loadSettings() {
    state.settings = await api.settings();
    renderSettings();
  }

  // 显示设置，没保存的草稿保留 / show the settings, a draft is kept
  function renderSettings() {
    const s = state.settings;
    if (!s) return;
    $("setting-language").value = state.lang;
    SETTINGS.forEach(([id, name, kind]) => {
      const value = name in state.draft ? state.draft[name] : s[name];
      if (kind === "checkbox") $(id).checked = value;
      else if ($(id).value !== String(value)) $(id).value = value;
    });
    text("setting-folder", [t("settings.storageNow", { folder: s.folder_now }), s.needs_restart ? t("settings.storageNext", { folder: s.folder_next }) : null].filter(Boolean).join("\n"));
    $("settings-dirty-badge").hidden = !Object.keys(state.draft).length;
  }

  // 没改过方式时，用设置里的默认方式 / use the default mode as long as the user has not chosen one
  function useDefaultMode() {
    if (!state.modeTouched && state.settings) state.mode = state.settings.default_mode;
  }

  // 保存或恢复默认，出错时指出是哪一项 / save or restore, and show which field is wrong
  async function saveSettings(action, message) {
    // 标出填错的一项 / mark the wrong field
    const wrong = (field) => SETTINGS.forEach(([id, name]) => $(id).classList.toggle("input-wrong", name === field));
    wrong(null);
    const saved = await attempt(async () => {
      try { return await action(); } catch (error) { wrong(error.field); throw error; }
    });
    if (!saved) return;
    Object.assign(state, { settings: saved, draft: {} });
    if (saved.language !== state.lang) switchLanguage(saved.language, false);
    useDefaultMode();
    renderSettings();
    renderCatalog();
    toast(t(message), "success");
  }

  /* ---------- 语言 / language ---------- */

  // 只重画文字，不请求数据 / only draw again, ask for nothing
  function switchLanguage(lang, save) {
    state.lang = lang === "en" ? "en" : "zh";
    remember(STORAGE.language, state.lang);
    i18n.setLanguage(state.lang);
    i18n.applyI18n(document);
    renderHeading();
    setOnline(state.online);
    [renderBlock, renderOverview, renderCatalog, renderPreflight, renderTasks, renderTablePicker, renderVersions, renderView, renderRefused, renderSchedules, renderSettings].forEach((render) => render());
    if (save) attempt(() => api.saveSettings({ language: state.lang }));
  }

  /* ---------- 事件和启动 / events and start ---------- */

  const LOAD = { overview: loadOverview, catalog: loadCatalog, tasks: loadTasks, raw: loadRaw, schedules: loadSchedules, settings: loadSettings };

  // 停止输入一会儿才查询 / wait until the user stops typing
  function later(action) {
    let timer;
    return (event) => { clearTimeout(timer); timer = setTimeout(() => action(event.target.value), 300); };
  }

  // 每个按钮和输入框做什么 / what every button and field does
  function bindEvents() {
    // 事件发生时做什么 / what to do when something happens
    const on = (id, event, action) => $(id).addEventListener(event, action);
    // 点击时 / when it is clicked
    const click = (id, action) => on(id, "click", () => action());
    // 改变时 / when it is changed
    const change = (id, action) => on(id, "change", (e) => action(e.target.value));

    click("btn-lang-toggle", () => switchLanguage(state.lang === "zh" ? "en" : "zh", true));
    change("setting-language", (value) => switchLanguage(value, true));
    click("btn-mobile-menu", () => { $("sidebar").classList.add("open"); $("sidebar-backdrop").hidden = false; });
    click("sidebar-backdrop", () => { $("sidebar").classList.remove("open"); $("sidebar-backdrop").hidden = true; });
    document.querySelectorAll("#sidebar-nav .nav-item").forEach((item) => item.addEventListener("click", () => navigate(item.dataset.route)));
    document.querySelectorAll("[data-nav-target]").forEach((item) => item.addEventListener("click", () => navigate(item.dataset.navTarget)));

    on("catalog-search-input", "input", (e) => { state.search = e.target.value; renderTree(); });
    // 看得见的表的 key / the keys of the tables that can be seen
    const visibleKeys = () => new Set(visibleTree().flatMap(keysIn));
    click("btn-catalog-select-all", () => select(visibleKeys(), () => true));
    click("btn-catalog-invert", () => select(visibleKeys(), (key) => !state.selected.has(key)));
    // 清空后重新开始，方案名也清掉，免得新任务用了旧名称 / start again: also clear the plan name, so a new task does not get the old one
    click("btn-catalog-clear", () => { state.selected.clear(); state.planName = ""; state.loadedPlan = null; renderCatalog(); });
    on("catalog-plan-name", "input", (e) => { state.planName = e.target.value; });
    document.querySelectorAll('input[name="catalog-mode"]').forEach((radio) => radio.addEventListener("change", () => { state.mode = radio.value; state.modeTouched = true; }));
    click("btn-open-preflight", checkSelection);
    click("btn-save-plan", () => savePlan(null));
    click("btn-update-plan", () => savePlan(state.loadedPlan));

    click("btn-preflight-cancel", () => closePreflight(true));
    click("btn-preflight-close", () => closePreflight(true));
    click("btn-preflight-confirm", confirmPreflight);
    on("pf-refresh-confirm", "change", (e) => { state.refreshConfirmed = e.target.checked; renderPreflight(); });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.preflight && !state.preflightSubmitting) closePreflight(true); });

    click("btn-block-resume", resumeAll);
    click("btn-disk-resume", resumeDisk);
    change("task-select", (value) => { chooseTask(Number(value)); document.activeElement.blur(); attempt(loadTasks); });
    on("task-only-failed", "change", (e) => { state.onlyFailed = e.target.checked; renderTaskTables(); });
    click("btn-task-pause", () => control("pause", "tasks.toastPaused", "warning"));
    click("btn-task-resume", () => control("continue", "tasks.toastResumed"));
    click("btn-task-stop", () => control("stop", "tasks.toastStopped", "warning"));
    click("btn-task-retry", () => state.task && openPreflight({ retry: state.task.id }));

    on("raw-table-search", "input", (e) => { state.tableSearch = e.target.value; renderTablePicker(); });
    change("raw-table-select", (value) => openTable({ tableKey: value, version: null }));
    change("raw-version-select", (value) => openTable({ version: value }));
    change("raw-view-select", (value) => { state.view = value; setFilter({}); });
    change("raw-area-select", (value) => setFilter({ areas: !value ? [] : state.view === "grid" ? [value] : [...new Set([...state.filter.areas, value])] }));
    change("raw-from-select", (value) => setFilter({ from: value }));
    change("raw-to-select", (value) => setFilter({ to: value }));
    change("raw-indicator-select", (value) => setFilter({ indicator: value }));
    on("raw-filter-input", "input", () => { state.typing = true; });
    on("raw-filter-input", "input", later((value) => { state.typing = false; setFilter({ keyword: value }); }));
    click("btn-raw-clear", () => { state.typing = false; setFilter({ ...NO_FILTER }); });
    click("btn-raw-prev", () => turnPage(-1));
    click("btn-raw-next", () => turnPage(1));
    change("refused-kind", (value) => attempt(() => loadRefused(value, 1)));
    click("btn-refused-prev", () => attempt(() => loadRefused(state.refused.kind, state.refused.page - 1)));
    click("btn-refused-next", () => attempt(() => loadRefused(state.refused.kind, state.refused.page + 1)));
    click("btn-refused-accept", () => askToAccept(true));
    click("btn-refused-cancel", () => askToAccept(false));
    click("btn-refused-confirm", acceptRefused);
    change("compare-select", (value) => { state.compareWith = value; state.changes = null; renderChanges(); });
    click("btn-compare", compareVersions);

    [["sched-name", "name"], ["sched-plan", "plan_id"], ["sched-frequency", "frequency"], ["sched-weekday", "day_of_week"], ["sched-monthday", "day_of_month"], ["sched-time", "time"], ["sched-mode", "mode"], ["sched-enabled", "enabled"]].forEach(([id, name]) => {
      on(id, "input", (e) => { state.schedule[name] = e.target.type === "checkbox" ? e.target.checked : e.target.value; state.scheduleDirty = true; renderScheduleForm(); });
    });
    click("btn-save-schedule", saveSchedule);
    click("btn-cancel-schedule", () => editSchedule(null));

    SETTINGS.forEach(([id, name, kind]) => on(id, "input", (e) => {
      // 数字框写错时是空的，交给后端报错 / a wrong number is empty here, the backend tells what is wrong
      state.draft[name] = kind === "checkbox" ? e.target.checked : kind === "number" ? (e.target.value === "" ? null : Number(e.target.value)) : e.target.value;
      $("settings-dirty-badge").hidden = false;
    }));
    click("btn-save-settings", () => saveSettings(() => api.saveSettings(state.draft), "settings.savedToast"));
    click("btn-reset-settings", () => saveSettings(api.resetSettings, "settings.resetToast"));
  }

  // 打开网页时运行一次 / runs once when the page opens
  async function start() {
    bindEvents();
    const chosen = recall(STORAGE.language); // 在保存之前先看有没有 / look before it is saved
    switchLanguage(state.lang, false);
    await attempt(loadSettings);
    // 换了浏览器时，用后端保存的语言 / in a new browser, use the language that the backend has saved
    if (state.settings && !chosen) switchLanguage(state.settings.language, false);
    useDefaultMode();
    renderCatalog();
    attempt(loadTasks); // 刷新网页后接着看原来的任务，不重新提交 / go on watching the same task, nothing is submitted again
    await navigate(state.route);
    poll();
  }

  start();
})();

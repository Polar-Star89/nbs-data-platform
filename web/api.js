/**
 * 网页和本机后端 server.py 之间的全部请求 / Every request from the page to the backend server.py on this computer
 * 出错时抛出 {code, field, message}，code 固定不变 / An error is {code, field, message}, the code never changes
 * 关于一张表的请求出错时还有 table，是表的编号，提示里要写出表名 / if the request was about one table, table is its key, the message names it
 */
(function () {
  "use strict";

  // 发一次请求，返回 data，出错时抛出错误 / send one request, return the data or throw the error
  async function ask(method, path, body) {
    let response;
    let answer;
    try {
      response = await fetch(path, {
        method,
        headers: body === undefined ? {} : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body)
      });
      answer = await response.json();
    } catch (_err) {
      throw { code: "NETWORK", field: null, message: "The backend does not answer" };
    }
    if (answer.error) {
      const about = /^\/api\/tables\/([^/?]+)/.exec(path);
      throw { ...answer.error, table: about ? decodeURIComponent(about[1]) : null };
    }
    return answer.data;
  }

  const id = encodeURIComponent;
  // 只读取 / only read
  const get = (path) => ask("GET", path);
  // 提交内容 / send something
  const post = (path, body) => ask("POST", path, body || {});

  window.NBS_API = {
    overview: () => get("/api/overview"),
    catalogTree: () => get("/api/catalog/tree"),
    catalogChanges: () => get("/api/catalog/changes"),
    savedCatalogs: () => get("/api/catalog/saved"),
    savedCatalog: (file) => get(`/api/catalog/saved/${id(file)}`),
    plans: () => get("/api/plans"),
    createPlan: (name, tables) => post("/api/plans", { name, selection: { tables } }),
    updatePlan: (planId, name, tables) => ask("PUT", `/api/plans/${id(planId)}`, { name, selection: { tables } }),
    deletePlan: (planId) => ask("DELETE", `/api/plans/${id(planId)}`, {}),
    // choice: {selection, mode, name} 或 {retry: 任务编号} / or {retry: number of a task}
    preflight: (choice) => post("/api/preflight", choice),
    createTask: (previewId, confirmRefresh) => post("/api/tasks", { preview_id: previewId, confirm_refresh: confirmRefresh }),
    tasks: () => get("/api/tasks?limit=20"),
    task: (taskId) => get(`/api/tasks/${taskId}`),
    taskLogs: (taskId, after) => get(`/api/tasks/${taskId}/logs?after=${after}`),
    controlTask: (taskId, action) => post(`/api/tasks/${taskId}/${action}`),
    // 网站限制访问后为什么停下，没有停下时是 null / why everything stopped after the website refused us, null if it did not
    block: () => get("/api/block"),
    // 磁盘写满后什么时候停下的，没有时是 null / when everything stopped because the disk was full, or null
    disk: () => get("/api/disk"),
    resumeDisk: (time) => post("/api/disk/resume", { time }),
    resume: (time) => post("/api/block/resume", { time }),
    savedTables: () => get("/api/tables"),
    versions: (key) => get(`/api/tables/${id(key)}/versions`),
    preview: (key, choice) => post(`/api/tables/${id(key)}/preview`, choice),
    grid: (key, choice) => post(`/api/tables/${id(key)}/grid`, choice),
    // 内容变少、没有换上的新版本，没有时是 null / the new version that was not used because it has less, or null
    refused: (key, kind, page) => get(`/api/tables/${id(key)}/refused?page=${page}${kind ? `&kind=${id(kind)}` : ""}`),
    // 现在用的是哪个版本，是不是还在换 / which version is in use, and is a switch still running
    inUse: (key) => get(`/api/tables/${id(key)}/in-use`),
    accept: (key, choice) => post(`/api/tables/${id(key)}/accept`, choice),
    versionChanges: (key, older, newer) => get(`/api/tables/${id(key)}/changes?old=${id(older)}&new=${id(newer)}`),
    schedules: () => get("/api/schedules"),
    createSchedule: (values) => post("/api/schedules", values),
    updateSchedule: (scheduleId, values) => ask("PUT", `/api/schedules/${id(scheduleId)}`, values),
    deleteSchedule: (scheduleId) => ask("DELETE", `/api/schedules/${id(scheduleId)}`, {}),
    settings: () => get("/api/settings"),
    saveSettings: (changes) => ask("PUT", "/api/settings", changes),
    resetSettings: () => post("/api/settings/reset")
  };
})();

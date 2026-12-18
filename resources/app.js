"use strict";

const $ = id => document.getElementById(id);
// A dropped page must never replace the local UI that owns the Python bridge.
window.addEventListener("dragover", event => event.preventDefault());
window.addEventListener("drop", event => event.preventDefault());
const paths = {
  download: "M12 3v12m-5-5 5 5 5-5M4 15v4a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-4",
  calendar: "M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM7 3v4m10-4v4M3 10h18M8 14h1m3 0h1m3 0h.1M8 17h1m3 0h1",
  history: "M3 4v5h5M3.3 9A9 9 0 1 1 4 16M12 7v5l3 2",
  clock: "M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0ZM12 6.5V12l3.5 2",
  gear: "M9.5 4 10 2h4l.5 2 2.5 1.5 2-.6 2 3.5-1.6 1.5v4.2l1.6 1.5-2 3.5-2-.6-2.5 1.5-.5 2h-4l-.5-2L7 18.5l-2 .6-2-3.5 1.6-1.5V9.9L3 8.4l2-3.5 2 .6ZM15.5 12a3.5 3.5 0 1 0-7 0 3.5 3.5 0 1 0 7 0Z",
  folder: "M2 7q0-2 2-2h6l2 2h8q2 0 2 2v9q0 2-2 2H4q-2 0-2-2ZM2 10h20",
  plus: "M5 12h14M12 5v14",
  close: "M6 6l12 12M6 18 18 6",
  template: "M3 3h18v18H3zM3 9h18M10 9v12",
  speed: "M3 18a10 10 0 1 1 18 0H3ZM12 14l5-6M6 12h.2M12 7h.2",
  search: "M18 10.5a7.5 7.5 0 1 0-15 0 7.5 7.5 0 1 0 15 0Zm-2 5.5 5 5",
  right: "m9 6 6 6-6 6",
  edit: "m4 16 13-13 4 4L8 20l-5 1Zm10-10 4 4",
  play: "M6 4v16l14-8Z",
  pause: "M8 5v14M16 5v14",
  retry: "M3 10a9 9 0 1 1 1.5 7M3 4v6h6",
  trash: "M3 6h18M9 6V3h6v3m-10 0 1 15h12l1-15m-9 4v7m4-7v7",
};

function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  const attrs = { viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
    "stroke-linecap": "round", "stroke-linejoin": "round", "stroke-width": 1.8,
    class: "ico", "aria-hidden": "true" };
  for (const [key, value] of Object.entries(attrs)) svg.setAttribute(key, value);
  return svg;
}

function el(tag, className = "", text = "") {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

for (const node of document.querySelectorAll("[data-icon]")) {
  node.replaceWith(icon(node.dataset.icon));
}
for (const node of document.querySelectorAll("button[title]")) {
  node.setAttribute("aria-label", node.title);
}

let api, options, jobs = [], page = "downloads", limit = 50;
let revision = null, lastDay;
let mode, editing, pending, toastTimer, pollTimer, refreshId = 0;
const titles = { downloads: "Загрузки", schedule: "Расписание", history: "История" };
const proxyModes = {none: "Без прокси", system: "Системный прокси", custom: "Свой прокси"};
const labels = {
  queued: "В очереди", running: "Загрузка",
  completed: "Завершено", paused: "На паузе", cancelled: "Отменено", failed: "Ошибка",
};

function toast(message, error = false) {
  clearTimeout(toastTimer);
  $("toast").classList.toggle("error", error);
  $("toast").textContent = message;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, error ? 7000 : 3200);
}

function showError(error) {
  const message = error.message || "Не удалось выполнить действие. Повторите попытку.";
  const box = Array.from(document.querySelectorAll("dialog[open] form > .error")).at(-1);
  if (box) {
    box.hidden = false;
    box.textContent = message;
  } else toast(message, true);
}

function bytes(value) {
  const units = ["Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ"];
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; ++i; }
  return value.toLocaleString("ru-RU", {maximumFractionDigits: i && value < 100 ? 1 : 0}) + " " + units[i];
}

function dateTime(epoch, short = false) {
  const d = new Date(epoch * 1000);
  const t = d.toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"});
  if (short && d.toDateString() === new Date().toDateString()) return "Сегодня, " + t;
  return d.toLocaleDateString("ru-RU") + ", " + t;
}

function localDate(date, withTime = false) {
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, withTime ? 16 : 10);
}

function duration(seconds) {
  const s = Math.ceil(seconds);
  return [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60]
    .map(n => String(n).padStart(2, "0")).join(":");
}

function pageTo(next) {
  page = next;
  $("pageTitle").textContent = titles[page];
  for (const btn of document.querySelectorAll("[data-page]")) {
    const current = page === btn.dataset.page;
    $(btn.dataset.page).hidden = !current;
    if (current) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  }
  $("newJob").querySelector("span").textContent = page === "schedule" ? "Запланировать" : "Новая загрузка";
  render();
  window.scrollTo(0, 0);
}

function track(ratio) {
  const bar = el("span", "track");
  const fill = el("span");
  fill.style.width = Math.min(100, ratio * 100) + "%";
  bar.append(fill);
  return bar;
}

function progress(job) {
  const box = el("div", "progress");
  const info = el("div", "meta");
  const running = job.status === "running";
  if (job.phase === "download" || job.downloaded || !running) {
    const ratio = job.total ? job.downloaded / job.total : 0;
    if (job.total) {
      box.append(track(ratio));
      info.append(el("b", "", (ratio * 100).toFixed(1).replace(".", ",") + "%"));
    }
    info.append(el("span", "", bytes(job.downloaded) + (job.total ? " из " + bytes(job.total) : "")));
    info.append(el("span", "", bytes(running ? job.speed : 0) + "/с"));
    if (running && job.speed && job.total > job.downloaded) {
      info.append(el("span", "", "Осталось " + duration((job.total - job.downloaded) / job.speed)));
    }
  } else {
    info.textContent = job.phase === "benchmark" ? "Подбор числа потоков…" : "Подключение к серверу…";
  }
  box.append(info);
  if (job.resumable === false && job.downloaded > 0) {
    const hint = el("div", "restartHint", "Сервер не поддерживает докачку. После паузы загрузка начнётся заново.");
    box.append(hint);
  }
  if (running && job.parts.length) {
    const details = el("details");
    const parts = el("div", "parts");
    details.append(el("summary", "", "Потоки (" + job.parts.length + ")"), parts);
    job.parts.forEach((p, index) => {
      const row = el("div");
      const values = el("div", "meta");
      const ratio = p.size ? p.downloaded / p.size : 0;
      const state = {connect: "Подключение", wait: "Ожидание", done: "Готово", failed: "Ошибка"}[p.status];
      const text = p.status.startsWith("retry") ? "Повтор " + p.retries : state || bytes(p.speed || 0) + "/с";
      values.append(el("b", "", "#" + (index + 1)), el("span", "", text),
        el("span", "", p.size ? Math.floor(100 * ratio) + "%" : bytes(p.downloaded)));
      row.append(values, track(ratio));
      parts.append(row);
    });
    box.append(details);
  }
  return box;
}

function jobRow(job) {
  const row = el("article", "job");
  row.dataset.id = job.id;
  row.dataset.status = job.status;
  const head = el("div", "jobHead");
  const identity = el("div", "identity");
  const meta = el("div", "meta");
  const buttons = el("div", "actions");
  function action(key, glyph, hint) {
    const btn = el("button", "iconBtn");
    btn.dataset.action = key;
    btn.title = hint;
    btn.setAttribute("aria-label", hint);
    btn.append(icon(glyph));
    buttons.append(btn);
  }
  const name = el("strong", "filename", job.name);
  name.title = job.directory;
  identity.append(name, meta);
  head.append(identity);
  if (job.status !== "scheduled") head.append(el("span", "badge " + job.status, labels[job.status]));
  head.append(buttons);
  row.append(head);
  const url = el("button", "sourceLink", "Копировать ссылку");
  url.dataset.action = "copy";
  url.title = "Скопировать полную ссылку";
  url.setAttribute("aria-label", url.title + " на " + job.name);
  meta.append(url);
  if (job.finished_at) {
    meta.append(el("span", "", dateTime(job.finished_at)));
    if (job.downloaded || job.status === "completed") meta.append(el("span", "", bytes(job.downloaded)));
    if (job.average_speed != null) {
      const average = el("span", "average", (job.speed_estimated ? "≈ " : "") + bytes(job.average_speed) + "/с");
      average.prepend(icon("speed"));
      average.title = job.speed_estimated ? "Приблизительная средняя скорость по доступным данным" :
        "Средняя скорость загрузки без учёта пауз";
      average.setAttribute("aria-label", average.title + " · " + average.textContent);
      meta.append(average);
    }
    if (job.status === "completed") action("folder", "folder", "Открыть папку файла");
    action("retry", "retry", "Скачать ещё раз");
    action("remove", "trash", "Удалить запись");
  } else {
    if (job.status === "scheduled") {
      meta.prepend(el("b", "", dateTime(job.scheduled_at)));
      action("start", "play", "Добавить в очередь сейчас");
      action("reschedule", "edit", "Изменить время запуска");
    } else if (job.status === "paused") {
      action("resume", "play", "Продолжить");
    } else {
      action("pause", "pause", "Приостановить");
    }
    action("cancel", "close", job.downloaded ? "Отменить загрузку и удалить временный файл" : "Отменить загрузку");
  }
  if (job.error) row.append(el("p", "error", job.error));
  if (job.status === "running" || (["paused", "queued"].includes(job.status) && (job.total || job.downloaded))) {
    row.append(progress(job));
  }
  return row;
}

// Keep action targets and keyboard focus stable while progress snapshots arrive.
function drawList(id, entries) {
  const list = $(id);
  const old = new Map(Array.from(list.children, n => [Number(n.dataset.id), n]));
  entries.forEach((job, index) => {
    let row = old.get(job.id);
    old.delete(job.id);
    const key = [job.status, job.scheduled_at, job.finished_at, job.error, job.name].join("/");
    if (row?.dataset.key !== key) {
      row?.remove();
      row = jobRow(job);
      row.dataset.key = key;
    } else if (job.status === "running") {
      const previous = row.querySelector(".progress");
      const update = progress(job);
      const expanded = previous.querySelector("details")?.open;
      const focused = previous.contains(document.activeElement);
      if (expanded && update.querySelector("details")) update.querySelector("details").open = true;
      previous.replaceWith(update);
      if (focused) update.querySelector("summary")?.focus({preventScroll:true});
    }
    if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
  });
  for (const row of old.values()) row.remove();
}

function render() {
  const order = j => j.scheduled_at || j.created_at;
  const rank = {running: 0, queued: 1, paused: 2};
  const active = jobs.filter(j => j.status in rank).sort((a,b) =>
    rank[a.status] - rank[b.status] || order(a) - order(b));
  const planned = jobs.filter(j => j.status === "scheduled").sort((a,b) => order(a) - order(b));
  const recent = jobs.filter(j => j.finished_at).sort((a,b) => b.finished_at - a.finished_at);
  for (const [id, count] of [["activeCount", active.length], ["plannedCount", planned.length]]) {
    $(id).textContent = count;
    $(id).hidden = !count || page === (id === "activeCount" ? "downloads" : "schedule");
  }
  if (page === "downloads") {
    const midnight = new Date().setHours(0,0,0,0) / 1000;
    const total = recent.reduce((sum,j) =>
      sum + (j.status === "completed" && j.finished_at >= midnight ? j.downloaded : 0), 0);
    $("speed").textContent = bytes(active.find(j => j.status === "running")?.speed || 0) + "/с";
    $("today").textContent = bytes(total);
    $("next").textContent = planned.length ? dateTime(planned[0].scheduled_at, true) : "Не запланирован";
    $("queueCount").textContent = active.length;
    $("queueCount").hidden = !active.length;
    $("emptyQueue").hidden = !!active.length;
    drawList("queueList", active);
    $("recent").hidden = !recent.length;
    drawList("recentList", recent.slice(0, 3));
  } else if (page === "schedule") {
    $("scheduleCount").textContent = planned.length;
    $("scheduleCount").hidden = !planned.length;
    $("cancelScheduled").disabled = !planned.length;
    if ($("confirm").open && pending.action === "cancelScheduled") {
      if (!planned.length) $("confirm").close();
      else $("confirmFile").textContent = "В расписании (" + planned.length + ")";
    }
    $("emptySchedule").hidden = !!planned.length;
    drawList("plannedList", planned);
  } else {
    const term = $("search").value.toLowerCase().trim();
    const status = $("filter").value;
    const visible = recent.filter(j => (!status || j.status === status) &&
      (!term || (j.name + " " + j.host).toLowerCase().includes(term)));
    drawList("historyList", visible.slice(0, limit));
    $("more").hidden = visible.length <= limit;
    $("emptyHistory").hidden = !!visible.length;
    $("emptyHistory").querySelector("h3").textContent = recent.length ? "Ничего не найдено" : "История пуста";
    const help = $("emptyHistory").querySelector("p");
    help.hidden = !recent.length;
    help.textContent = recent.length ? "Измените запрос или выберите другой статус." : "";
  }
}

function showOptions(value) {
  options = value;
  const {directory, space, proxy} = options;
  const host = proxy.host.includes(":") ? "[" + proxy.host + "]" : proxy.host;
  $("modeLabel").textContent = proxy.mode === "custom" ? proxy.scheme.toUpperCase() + " " +
    host + ":" + proxy.port : proxyModes[proxy.mode];
  $("drive").textContent = directory.match(/^[A-Z]:/i) ? "Диск " + directory.slice(0,2) : directory;
  $("disk").title = $("openDefault").title = directory;
  $("disk").querySelector(".track").hidden = !space?.total;
  $("used").style.width = space?.total ? (100 - 100 * space.free / space.total) + "%" : "0";
  $("free").textContent = space ? "Свободно " + bytes(space.free) : "Диск недоступен";
}

async function refresh() {
  clearTimeout(pollTimer);
  const id = ++refreshId;
  let delay = 3000;
  try {
    const next = await api.jobs(revision);
    if (id !== refreshId) return;
    const today = new Date().toDateString();
    if (next.jobs) jobs = next.jobs;
    if (next.progress) Object.assign(jobs.find(j => j.status === "running"), next.progress);
    if (next.jobs || lastDay !== today || (next.progress && page === "downloads")) render();
    revision = next.revision;
    lastDay = today;
    if (jobs.some(j => j.status === "running" || j.status === "queued")) delay = 600;
    else if (jobs.some(j => j.status === "scheduled")) delay = 1200;
  } catch (error) {
    showError(error);
  } finally {
    if (id === refreshId) pollTimer = setTimeout(refresh, delay);
  }
}

function fieldset(id, visible) {
  $(id).hidden = $(id).disabled = !visible;
}

function updateProxy() {
  const selected = $("details").elements.proxyMode.value;
  const custom = mode === "settings" && selected === "custom";
  fieldset("customProxy", custom);
  $("proxyHint").textContent = {
    none: "Программа игнорирует настройки прокси Windows.",
    system: "Программа учитывает исключения Windows.",
    custom: "Один сервер для всех загрузок.",
  }[selected];
  const saved = options.proxy;
  const same = saved.has_password && saved.host === $("proxyHost").value.trim() &&
    saved.port === $("proxyPort").valueAsNumber && saved.scheme === $("proxyScheme").value &&
    saved.username === $("proxyLogin").value.trim();
  $("forgetRow").hidden = !same;
  if (!same) $("forgetPassword").checked = false;
  $("proxyPassword").disabled = $("forgetPassword").checked;
  $("proxyPassword").placeholder = same && !$("forgetPassword").checked ? "Пароль сохранён" : "Необязательно";
}

function proxyForm() {
  const selected = $("details").elements.proxyMode.value;
  if (selected !== "custom") return {mode:selected};
  return {
    mode:selected, scheme:$("proxyScheme").value, host:$("proxyHost").value.trim(),
    port:$("proxyPort").valueAsNumber, username:$("proxyLogin").value.trim(),
    password:$("forgetPassword").checked ? "" : $("proxyPassword").value,
    forget_password:$("forgetPassword").checked,
  };
}

function updateEditor() {
  const adding = mode === "new" || mode === "template";
  const byTemplate = mode === "template";
  const later = $("later").checked;
  $("source").hidden = !adding;
  $("single").setAttribute("aria-pressed", String(!byTemplate));
  $("batch").setAttribute("aria-pressed", String(byTemplate));
  fieldset("fileFields", mode === "new");
  fieldset("batchFields", byTemplate);
  fieldset("preferences", mode !== "reschedule");
  fieldset("proxySettings", mode === "settings");
  updateProxy();
  $("toggleLater").hidden = !adding;
  fieldset("scheduleFields", mode === "reschedule" || (adding && later));
  $("timing").hidden = mode === "settings";
  $("scheduleHint").hidden = $("scheduleFields").hidden;
  schedulePreview();
  $("dirLabel").textContent = mode === "settings" ? "Папка загрузок по умолчанию" : "Сохранить в папку";
  $("streams").hidden = $("streams").disabled = $("streamMode").value === "auto";
  $("streamHint").hidden = mode !== "settings";
  $("dialogTitle").textContent = {settings: "Настройки", reschedule: "Изменить время запуска"}[mode] ||
    (later ? "Запланировать загрузку" : "Новая загрузка");
  $("submitJob").textContent = !adding ? "Сохранить" : later ? "Запланировать" : "Скачать";
}

function fileCount() {
  return 1 + ($("end").valueAsNumber - $("start").valueAsNumber) / 86400000;
}

function schedulePreview() {
  const count = fileCount();
  const series = mode === "template" && $("later").checked && count > 1;
  const daily = series && $("seriesMode").value === "daily";
  $("seriesPlan").hidden = $("seriesMode").disabled = !series;
  $("timing").classList.toggle("series", series);
  $("timeLabel").hidden = !series && mode !== "reschedule";
  $("timeLabel").textContent = daily ? "Первый запуск" : series ? "Запуск всей серии" : "Начать по местному времени";
  $("when").setAttribute("aria-label", $("timeLabel").textContent);
  const first = new Date($("when").value);
  let hint = "Время местное. Пропущенная загрузка начнётся при следующем запуске.";
  if (series && Number.isFinite(first.getTime())) {
    const last = new Date(first);
    last.setDate(first.getDate() + count - 1);
    const clock = $("when").value.slice(11, 16);
    const format = d => d.toLocaleDateString("ru-RU");
    hint = daily ? "Ежедневно в " + clock + " с " + format(first) + " по " + format(last) + " включительно." :
      "Все файлы встанут в очередь " + format(first) + " в " + clock + ".";
  }
  $("scheduleHint").textContent = hint;
}

let templates = [], previewTimer, previewId = 0, markerTarget = $("pattern");

function templateData() {
  const clock = $("fileTime").value;
  return {
    id: Number($("templateList").value) || null,
    pattern: $("pattern").value.trim(),
    filename: $("templateFilename").value.trim(),
    file_time: $("fileTime").disabled ? "00:00:00" : clock.length === 5 ? clock + ":00" : clock,
    directory: $("directory").value.trim(),
    streams: $("streamMode").value === "auto" ? 0 : $("streams").valueAsNumber,
  };
}

function fillTemplates(selected = "") {
  const list = $("templateList");
  list.replaceChildren(new Option("Новый шаблон", ""));
  for (const item of templates) list.add(new Option(item.title, String(item.id)));
  list.value = String(selected);
  $("deleteTemplate").hidden = !list.value;
}

function applyTemplate() {
  const current = templates.find(item => item.id === Number($("templateList").value));
  const prefs = current || options;
  $("pattern").value = current?.pattern || "";
  $("templateFilename").value = current?.filename || "";
  $("fileTime").value = current?.file_time || "00:00:00";
  $("directory").value = prefs.directory;
  $("streamMode").value = prefs.streams ? "manual" : "auto";
  $("streams").value = prefs.streams || 4;
  $("deleteTemplate").hidden = !current;
  $("saveTemplate").textContent = "Сохранить шаблон";
  $("details").querySelector(".error").hidden = true;
  markerTarget = $("pattern");
  updateEditor();
  preview();
}

function preview() {
  clearTimeout(previewTimer);
  const id = ++previewId;
  const output = $("templatePreview");
  const usesTime = /\{(time|HH|mm|ss)\}/.test($("pattern").value + " " + $("templateFilename").value);
  $("fileTimeLabel").hidden = $("fileTime").disabled = !usesTime;
  schedulePreview();
  if (mode !== "template" || !$("pattern").value.trim()) {
    output.hidden = true;
    return;
  }
  previewTimer = setTimeout(async () => {
    const data = {...templateData(), start: $("start").value};
    let result;
    try {
      result = await api.preview_template(data);
    } catch (error) {
      result = {error:"Не удалось построить ссылку. Проверьте шаблон."};
    }
    if (id !== previewId || !$("editor").open) return;
    output.hidden = false;
    output.classList.toggle("invalid", !!result.error || !(fileCount() > 0));
    if (result.error || !(fileCount() > 0)) {
      output.textContent = result.error || "Конец периода должен быть не раньше начала.";
      return;
    }
    const count = fileCount();
    output.replaceChildren(el("strong", "", result.name + (count > 1 ? " и ещё " + (count - 1) : "")),
      el("span", "", result.url));
  }, 140);
}

function insertMarker(field) {
  if (!field) return;
  markerTarget.setRangeText("{" + field + "}", markerTarget.selectionStart, markerTarget.selectionEnd, "end");
  markerTarget.focus();
  markerTarget.dispatchEvent(new Event("input", {bubbles:true}));
}

$("templateList").onchange = applyTemplate;
for (const input of [$("pattern"), $("templateFilename")]) input.onfocus = () => { markerTarget = input; };
for (const button of document.querySelectorAll("[data-marker]")) {
  button.onclick = () => insertMarker(button.dataset.marker);
}
$("extraMarker").onchange = () => {
  insertMarker($("extraMarker").value);
  $("extraMarker").value = "";
};
$("saveTemplate").onclick = () => {
  if (!$("pattern").reportValidity() || !$("directory").reportValidity() ||
      !$("streams").reportValidity() || !$("fileTime").reportValidity()) return;
  const current = templates.find(item => item.id === Number($("templateList").value));
  $("templateTitle").value = current?.title || "";
  $("templateForm").querySelector(".error").hidden = true;
  $("details").querySelector(".error").hidden = true;
  $("templateDialog").showModal();
  $("templateTitle").select();
};
bindForm("templateForm", async () => {
  const data = {...templateData(), title:$("templateTitle").value.trim()};
  const id = await api.save_template(data);
  templates = await api.templates();
  fillTemplates(id);
  $("templateDialog").close();
  $("saveTemplate").textContent = "Сохранено";
});
$("deleteTemplate").onclick = () => {
  const item = templates.find(t => t.id === Number($("templateList").value));
  if (item) confirmAction({action:"deleteTemplate", id:item.id}, "Удалить шаблон?", item.title,
    "Все созданные задания сохранятся.", "Удалить шаблон");
};

function openEditor(type, later = false, job = null) {
  if (!options) return;
  editing = job;
  mode = type;
  $("details").reset();
  $("details").querySelector(".error").hidden = true;
  $("directory").value = options.directory;
  $("url").value = $("quickUrl").value.trim();
  $("streamMode").value = options.streams ? "manual" : "auto";
  $("streams").value = options.streams || 4;
  $("streams").max = options.max_streams;
  const proxy = options.proxy;
  $("details").elements.proxyMode.value = proxy.mode;
  $("proxyScheme").value = proxy.scheme;
  $("proxyHost").value = proxy.host;
  $("proxyPort").value = proxy.port;
  $("proxyLogin").value = proxy.username;
  $("start").value = $("end").value = localDate(new Date());
  $("start").dataset.previous = $("start").value;
  fillTemplates();
  $("fileTime").value = "00:00:00";
  markerTarget = $("pattern");
  $("saveTemplate").textContent = "Сохранить шаблон";
  $("later").checked = later;
  $("when").value = localDate(new Date(job ? job.scheduled_at * 1000 : Date.now() + 3600000), true);
  $("when").dataset.autoDate = $("when").value.slice(0, 10);
  preview();
  updateEditor();
  $("editor").showModal();
  $("details").querySelector(".fields").scrollTop = 0;
  $({settings:"directory", reschedule:"when", template:templates.length ? "templateList" : "pattern", new:"url"}[mode]).focus();
}

function scheduleTime() {
  const value = $("when").value;
  const dt = new Date(value);
  if (!Number.isFinite(dt.getTime()) || dt.getTime() <= Date.now() || localDate(dt, true) !== value) {
    throw new Error("Укажите дату и время в будущем по часам компьютера.");
  }
  return dt.getTime() / 1000;
}

async function add(data) {
  const requested = data.template ? fileCount() : 1;
  const n = await api.add(data);
  if ($("editor").open) $("editor").close();
  if (!data.template) $("quickUrl").value = "";
  pageTo(data.scheduled_at ? "schedule" : "downloads");
  const message = (data.scheduled_at ? "Добавлено в расписание" : "Добавлено в очередь") + " (" + n + ")";
  toast(requested > n ? message + ". Пропущено повторов (" + (requested - n) + ")" : message);
  await refresh();
}

async function submitEditor() {
  const directory = $("directory").value.trim();
  const streams = $("streamMode").value === "auto" ? 0 : $("streams").valueAsNumber;
  if (mode === "settings") {
    const change = proxyForm();
    const old = options.proxy;
    showOptions(await api.save(directory, streams, change));
    const changed = Object.keys(old).some(key => old[key] !== options.proxy[key]) || !!change.password;
    const stopTest = changed && checking;
    if (stopTest) await testCommand("cancel");
    if (changed) $("lastTest").hidden = true;
    $("editor").close();
    toast(stopTest ? "Настройки сохранены. Проверка скорости остановлена." : "Настройки сохранены");
  } else if (mode === "reschedule") {
    await api.action(editing.id, "reschedule", scheduleTime());
    $("editor").close();
    toast("Время запуска изменено");
    await refresh();
  } else {
    await add({
      directory, streams, url: $("url").value.trim(), name: $("name").value.trim(),
      ...(mode === "template" ? {...templateData(), template:true, start:$("start").value, end:$("end").value} : {}),
      scheduled_at: $("later").checked ? scheduleTime() : null,
      daily: $("seriesMode").value === "daily",
    });
  }
}

function confirmAction(request, title, subject, message, button) {
  pending = request;
  $("confirmTitle").textContent = title;
  $("confirmFile").textContent = subject;
  $("confirmText").textContent = message;
  $("agree").textContent = button;
  $("decision").querySelector(".error").hidden = true;
  $("confirm").showModal();
}

$("cancelScheduled").onclick = () => {
  const count = jobs.filter(job => job.status === "scheduled").length;
  if (!count) return;
  confirmAction({action:"cancelScheduled"}, "Отменить все запланированные загрузки?",
    "В расписании (" + count + ")",
    "Отменённые задания останутся в истории. Загрузки в очереди и на паузе сохранятся.", "Отменить все");
};

async function perform(job, action) {
  if (action === "copy") {
    await api.copy_url(job.id);
    return toast("Ссылка скопирована");
  }
  if (action === "folder") return api.open_folder(job.id);
  if (action === "reschedule") return openEditor(action, true, job);
  if (action === "remove") {
    return confirmAction({id:job.id, action}, "Удалить запись из истории?", job.name,
      "Файлы на диске останутся без изменений.", "Удалить запись");
  }
  await api.action(job.id, action);
  if (action === "cancel") {
    toast("Загрузка отменена");
  } else if (action === "pause" || action === "resume") {
    toast(action === "pause" ? "Загрузка на паузе" : "Файл возвращён в очередь");
  } else {
    pageTo("downloads");
  }
  await refresh();
}

function bindForm(id, handler) {
  $(id).onsubmit = async event => {
    event.preventDefault();
    const submit = $(id).querySelector('button[type="submit"]');
    if (!api || submit.disabled) return;
    submit.disabled = true;
    try { await handler(); }
    catch (error) { showError(error); }
    finally { submit.disabled = false; }
  };
}

bindForm("quickForm", () => add({
  url: $("quickUrl").value.trim(), directory: options.directory, streams: options.streams,
}));
bindForm("details", submitEditor);
bindForm("decision", async () => {
  if (pending.action === "deleteTemplate") {
    await api.delete_template(pending.id);
    templates = await api.templates();
    fillTemplates();
    applyTemplate();
  } else if (pending.action === "cancelScheduled") {
    const count = await api.cancel_scheduled();
    toast(count ? "Отменено заданий (" + count + ")" : "Расписание уже пусто");
  } else {
    await api.action(pending.id, pending.action);
  }
  $("confirm").close();
  await refresh();
});

document.querySelector("main").addEventListener("click", async event => {
  const btn = event.target.closest("[data-action]");
  if (!btn || btn.disabled) return;
  const job = jobs.find(j => j.id === Number(btn.closest(".job").dataset.id));
  if (!job) return;
  const keyboardToggle = event.detail === 0 && btn.matches("[data-action=pause], [data-action=resume]");
  btn.disabled = true;
  try { await perform(job, btn.dataset.action); }
  catch (error) { showError(error); }
  finally {
    btn.disabled = false;
    if (keyboardToggle && document.activeElement === document.body) {
      $("queueList").querySelector('[data-id="' + job.id + '"] :is([data-action=pause], [data-action=resume])')?.focus();
    }
  }
});

for (const btn of document.querySelectorAll("[data-page]")) btn.onclick = () => pageTo(btn.dataset.page);
for (const btn of document.querySelectorAll("[data-close]")) btn.onclick = () => btn.closest("dialog").close();
$("showHistory").onclick = () => pageTo("history");
$("search").oninput = $("filter").onchange = () => { limit = 50; render(); };
$("more").onclick = () => { limit += 50; render(); };
$("disk").onclick = $("openDefault").onclick = () => api.open_folder().catch(showError);
$("settingsButton").onclick = () => openEditor("settings");
$("connectionMode").onclick = () => {
  openEditor("settings");
  if ($("editor").open) $("proxyModes").querySelector(":checked").focus();
};
$("proxySettings").oninput = updateProxy;
$("proxySettings").onchange = updateProxy;
$("editor").onclose = () => { $("proxyPassword").value = ""; };
$("newJob").onclick = () => openEditor("new", page === "schedule");
$("scheduleQuick").onclick = $("scheduleFirst").onclick = () => openEditor("new", true);
$("templatesQuick").onclick = () => openEditor("template");
$("batch").onclick = () => { mode = "template"; updateEditor(); preview(); };
$("single").onclick = () => { mode = "new"; updateEditor(); };
$("later").onchange = () => {
  updateEditor();
  if ($("later").checked) $("scheduleHint").scrollIntoView({block:"nearest"});
};
$("streamMode").onchange = updateEditor;
$("seriesMode").onchange = $("when").oninput = schedulePreview;
$("batchFields").oninput = preview;
$("details").addEventListener("input", () => { $("saveTemplate").textContent = "Сохранить шаблон"; });
$("start").onchange = () => {
  const start = $("start");
  if (!start.value) return;
  if ($("end").value === start.dataset.previous || $("end").value < start.value) {
    $("end").value = start.value;
  }
  // Follow the first file date until the user chooses another first launch day.
  const when = $("when");
  if (when.value.slice(0, 10) === when.dataset.autoDate) {
    const earliest = localDate(new Date(Date.now() + 3600000));
    when.dataset.autoDate = start.value > earliest ? start.value : earliest;
    when.value = when.dataset.autoDate + when.value.slice(10);
  }
  start.dataset.previous = start.value;
  preview();
};
$("browse").onclick = async () => {
  try {
    const folder = await api.browse($("directory").value);
    if (folder) {
      $("directory").value = folder;
      $("directory").dispatchEvent(new Event("input", {bubbles:true}));
    }
  } catch (error) { showError(error); }
};

let testTimer, testId = 0, checking = false;

function speedChart(samples) {
  const max = Math.max(1, ...samples.map(sample => sample[2]));
  const elapsed = Math.max(0.001, samples.at(-1)?.[0] || 0);
  const points = samples.map(([t, , rate]) => (480 * t / elapsed) + " " + (68 - 60 * rate / max));
  const line = points.length ? "M0 68L" + points.join("L") : "";
  $("trace").setAttribute("d", line);
}

function showTest(state) {
  checking = state.status === "running";
  const done = state.status === "done";
  const mbps = (state.speed * 8 / 1e6).toLocaleString("ru-RU", {maximumFractionDigits:2});
  $("testRoute").textContent = "Cloudflare (" + proxyModes[state.mode].toLowerCase() + ")";
  $("testMbps").textContent = state.speed ? mbps : "—";
  $("testLatency").textContent = state.latency == null ? "—" : Math.round(state.latency) + " мс";
  $("testRate").textContent = state.speed ? bytes(state.speed) + "/с" : "—";
  $("testBytes").textContent = bytes(state.received || 0);
  speedChart(state.samples || []);
  $("testMessage").classList.toggle("error", !!state.error);
  $("testMessage").textContent = state.error || (checking ?
    (state.latency == null ? "Проверяем задержку…" : "Измеряем скорость скачивания…") + " До " + bytes(state.limit) + " трафика." :
    done ? dateTime(state.finished_at) : "Проверка остановлена.");
  $("testAction").textContent = checking ? "Остановить" : "Проверить ещё раз";
  $("testDialog").querySelector("footer [data-close]").textContent = checking ? "Свернуть" : "Закрыть";
  $("checkSpeed").querySelector("span").textContent = checking ? "Идёт проверка…" : "Проверить скорость";
  $("lastTest").hidden = !done;
  if (done) $("lastTest").textContent = mbps + " Мбит/с";
  if (state.error && !$("testDialog").open) toast(state.error, true);
}

async function testCommand(command) {
  clearTimeout(testTimer);
  const id = ++testId;
  if (command !== "status") $("testAction").disabled = true;
  if (command === "start") {
    $("testActive").hidden = !jobs.some(j => j.status === "running");
    showTest({status:"running", mode:options.proxy.mode, limit:16 * 1024 ** 2});
  }
  try {
    const state = await api.speed_test(command);
    if (id !== testId) return;
    showTest(state);
    if (checking) testTimer = setTimeout(() => testCommand("status"), 180);
  } catch (error) {
    if (id === testId) showTest({status:"error", mode:options.proxy.mode, error:"Не удалось выполнить проверку."});
  } finally {
    if (id === testId) $("testAction").disabled = false;
  }
}

$("checkSpeed").onclick = () => {
  if (!options) return;
  $("testDialog").showModal();
  if (!checking) testCommand("start");
};
$("lastTest").onclick = () => $("testDialog").showModal();
$("testAction").onclick = () => testCommand(checking ? "cancel" : "start");

async function initialize() {
  if (api) return;
  api = window.pywebview.api;
  try {
    showOptions(await api.options());
    templates = await api.templates();
    await refresh();
    document.body.dataset.ready = "yes";
    setInterval(() => api.options().then(showOptions).catch(showError), 30000);
  } catch (error) { showError(error); }
}

window.addEventListener("pywebviewready", initialize);
if (window.pywebview?.api) initialize();

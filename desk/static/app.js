"use strict";
const BASE = document.body.dataset.base || "";
const STATUS = {unverified: "не подтверждена", new: "новая", triaged: "разобрана", in_progress: "в работе",
  waiting_reporter: "ждём автора", resolved: "решена", closed: "закрыта", duplicate: "дубль"};
const NEXT = {unverified: ["new", "triaged", "closed"], new: ["triaged", "in_progress", "waiting_reporter", "resolved", "closed"],
  triaged: ["in_progress", "waiting_reporter", "resolved", "closed"], in_progress: ["triaged", "waiting_reporter", "resolved", "closed"],
  waiting_reporter: ["in_progress", "resolved", "closed"], resolved: ["in_progress", "closed"], closed: ["in_progress"], duplicate: ["in_progress"]};
const INCIDENT = `Разбор инцидента
1. Что случилось (как видел пользователь):
2. Когда (UTC): начало … обнаружение … конец …, длилось …
3. Кого задело: пользователей …, заявок …, потеряно …, обход …
4. Причина (и почему не поймали раньше):
5. Что сделали, чтобы вернуть работу:
6. Что меняем, чтобы не повторилось (со ссылками):`;

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const state = {queue: "overdue", items: [], me: null, open: null, view: "queue"};

async function api(path, body) {
  const r = await fetch(BASE + path, body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)});
  if (r.status === 401) { location.href = BASE + "/"; throw new Error("нужен вход"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `ошибка ${r.status}`);
  return data;
}

function toast(text, err) {
  const t = $("#toast");
  t.textContent = text; t.className = err ? "err" : ""; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), err ? 6000 : 2500);
}

const when = (iso) => iso ? new Date(iso).toLocaleString("ru-RU", {day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit"}) : "";
function due(sla) {
  if (!sla) return "";
  if (sla.overdue === "respond") return `<span class="late">нет реакции</span>`;
  if (sla.overdue === "resolve") return `<span class="late">не решена в срок</span>`;
  const by = sla.resolve_by || sla.respond_by;
  return by ? `до ${when(by)}` : "";
}
const sev = (s) => s ? `<span class="badge ${s}">${s.toUpperCase()}</span>` : `<span class="hint">—</span>`;
const st = (s) => `<span class="badge st-${s}">${esc(STATUS[s] || s)}</span>`;
const product = (i) => i.product ? `${esc(i.product.name)}${i.product.component ? `<br><span class="hint">${esc(i.product.component)}</span>` : ""}` : esc(i.item || "");

function queueQuery(q) {
  const p = new URLSearchParams({queue: q});
  const sevf = $("#f-severity").value, prod = $("#f-product").value;
  if (sevf) p.set("severity", sevf);
  if (prod) p.set("product", prod);
  return "/api/issues?" + p;
}

async function loadQueue() {
  try {
    const d = await api(queueQuery(state.queue));   // список, счётчики очередей и продукты – одним запросом
    state.items = d.items;
    for (const li of document.querySelectorAll("#queues li")) {
      if (li.dataset.q !== "all") $("i", li).textContent = d.counts[li.dataset.q] || "";
    }
    const known = new Set([...document.querySelectorAll("#f-product option")].map((o) => o.value));
    for (const name of d.products) if (!known.has(name)) $("#f-product").insertAdjacentHTML("beforeend", `<option>${esc(name)}</option>`);
  } catch (e) { toast(e.message, true); state.items = []; }
  renderRows();
}

function renderRows() {
  const needle = $("#search").value.trim().toLowerCase();
  const rows = state.items.filter((i) => !needle || i.id.includes(needle) || i.title.toLowerCase().includes(needle));
  $("#rows").innerHTML = rows.map((i) => `<tr data-id="${i.id}" class="${state.open === i.id ? "sel" : ""}">
    <td>${esc(i.title)}<br><span class="id">${i.id}${i.kind === "error" ? " · сбой" : i.kind === "gap" ? " · пробел" : ""}</span></td>
    <td>${product(i)}</td><td>${sev(i.severity)}</td><td>${st(i.status)}</td><td>${due(i.sla)}</td>
    <td>${esc(i.assignee || "")}</td><td>${i.reporters_count || 1}</td><td>${when(i.created_at)}</td></tr>`).join("");
  $("#empty").hidden = rows.length > 0;
}

async function openIssue(id) {
  state.open = id;
  renderRows();
  let i;
  try { i = await api(`/api/issues/${id}`); } catch (e) { return toast(e.message, true); }
  document.querySelector("main").classList.add("with-card");
  const card = $("#card");
  card.hidden = false;
  const fields = Object.entries(i.fields || {}).filter(([k]) => !["did", "expected", "got"].includes(k));
  const links = (i.links || []).map((l) => `<a href="${esc(l.url)}" target="_blank" rel="noopener">${esc(l.label || l.kind)}</a>`).join(", ");
  const files = (i.files || []).map((f) => f.download ? `<a href="${esc(f.download.url)}">${esc(f.name)}</a>` : esc(f.name)).join(", ");
  card.innerHTML = `<button class="close" title="Закрыть">×</button>
    <span class="id hint">${i.id}</span><h2>${esc(i.title)}</h2>
    ${st(i.status)} ${sev(i.severity)} ${i.fixed_in ? `<span class="badge">исправлено в ${esc(i.fixed_in)}</span>` : ""}
    <dl class="meta">
      <dt>Продукт</dt><dd>${product(i)} ${i.product?.version ? `<span class="hint">версия ${esc(i.product.version)}</span>` : ""}</dd>
      <dt>Срок</dt><dd>${due(i.sla) || "—"}</dd>
      <dt>Исполнитель</dt><dd>${esc(i.assignee || "—")}</dd>
      <dt>Авторов</dt><dd>${i.reporters_count || 1}${i.duplicate_of ? ` · дубль ${esc(i.duplicate_of)}` : ""}</dd>
      <dt>Ответ автору</dt><dd>${i.reply_ok ? "можно" : "автор не согласился"}</dd>
      <dt>Пришла</dt><dd>${when(i.created_at)} · ${esc(i.way_in || "")}</dd>
      ${fields.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}
      ${links ? `<dt>Ссылки</dt><dd>${links}</dd>` : ""}
      ${files ? `<dt>Файлы</dt><dd>${files}</dd>` : ""}
    </dl>
    <div class="text">${esc(i.text)}</div>
    <div class="actions">
      <div class="row"><select id="a-status">${(NEXT[i.status] || []).map((s) => `<option value="${s}">${STATUS[s]}</option>`).join("")}</select>
        <button data-act="status">Сменить статус</button></div>
      <div class="row"><select id="a-sev"><option value="">серьёзность…</option><option value="s1">S1 – блокирует</option>
        <option value="s2">S2 – мешает, есть обход</option><option value="s3">S3 – мелочь, вопрос</option></select>
        <button data-act="severity">Поставить</button></div>
      <div class="row"><input id="a-assignee" placeholder="исполнитель" value="${esc(i.assignee || "")}">
        <button data-act="assign">Назначить</button><button data-act="take">Взять себе</button></div>
      <div class="row"><input id="a-fixed" placeholder="исправлено в версии" value="${esc(i.fixed_in || "")}">
        <button data-act="fixed">Записать</button></div>
      <div class="row"><select id="a-kind" style="flex:.5"><option value="mr">MR</option><option value="commit">коммит</option>
        <option value="upstream">апстрим</option><option value="task">задача</option><option value="other">другое</option></select>
        <input id="a-url" placeholder="https://…"><button data-act="link">Ссылка</button></div>
      <textarea id="a-note" placeholder="Комментарий (внутренний, автор не видит). К смене статуса и серьёзности – причина."></textarea>
      <div class="row"><button data-act="comment" class="primary">Комментарий</button><button data-act="incident">Шаблон разбора инцидента</button></div>
      <div class="row"><input id="a-dup" placeholder="основная заявка ri-…"><button data-act="dup">Это дубль</button></div>
      ${i.reply_ok ? `<textarea id="a-reply" placeholder="Письмо автору в «Сообщения» – что случилось, что сделали, что делать ему. Без внутренних имён и данных из логов."></textarea>
      <div class="row"><button data-act="ask">Спросить автора</button><button data-act="reply" class="danger">Ответить и решить</button></div>` : ""}
    </div>
    <h3>История</h3>
    <ul class="timeline">${(i.comments || []).slice().reverse().map((c) => `<li class="${c.visibility === "reporter" ? "reporter" : ""}">
      <span class="when">${when(c.at)} · ${esc(c.author)}${c.visibility === "reporter" ? " · автору" : ""}</span><br>${esc(c.text).replace(/\n/g, "<br>")}</li>`).join("") || "<li class='hint'>пока пусто</li>"}</ul>`;
  $(".close", card).onclick = () => { card.hidden = true; state.open = null; document.querySelector("main").classList.remove("with-card"); renderRows(); };
  card.querySelectorAll("[data-act]").forEach((b) => b.onclick = () => act(i, b.dataset.act));
}

async function act(i, what) {
  const note = $("#a-note").value;
  const post = (action, body) => api(`/api/issues/${i.id}/${action}`, body);
  try {
    if (what === "incident") { $("#a-note").value = INCIDENT; return $("#a-note").focus(); }
    if (what === "status") await post("status", {status: $("#a-status").value, note});
    else if (what === "severity") {
      if (!$("#a-sev").value) return toast("выберите серьёзность", true);
      await post("tracking", {severity: $("#a-sev").value, note});
    } else if (what === "assign" || what === "take") await post("assignee", {assignee: what === "take" ? state.me.email : ($("#a-assignee").value.trim() || null)});
    else if (what === "fixed") await post("tracking", {fixed_in: $("#a-fixed").value.trim() || null, note});
    else if (what === "link") {
      const url = $("#a-url").value.trim();
      if (!url.startsWith("https://")) return toast("ссылка – https://…", true);
      await post("tracking", {add_links: [{kind: $("#a-kind").value, url}], note});
    } else if (what === "comment") {
      if (!note.trim()) return toast("пустой комментарий", true);
      await post("comments", {text: note});
    } else if (what === "dup") await post("duplicate", {of: $("#a-dup").value.trim()});
    else if (what === "ask" || what === "reply") {
      const text = $("#a-reply").value.trim();
      if (!text) return toast("напишите текст письма", true);
      if (!confirm(`Отправить автору заявки ${i.id} письмо в «Сообщения»?\n\n${text}`)) return;
      await post(what, {text, resolve: what === "reply"});
    }
    toast("готово");
    await openIssue(i.id);
    loadQueue();
  } catch (e) { toast(e.message, true); }
}

async function loadIncidents() {
  const el = $("#stats");
  el.innerHTML = "<p class='hint'>загрузка…</p>";
  try {
    const all = (await api("/api/issues?queue=all&severity=s1")).items;
    const open = all.filter((i) => !["resolved", "closed", "duplicate"].includes(i.status));
    const done = all.filter((i) => ["resolved", "closed"].includes(i.status));
    const row = (i) => `<tr data-id="${i.id}"><td>${esc(i.title)}<br><span class="id">${i.id}</span></td><td>${product(i)}</td>
      <td>${st(i.status)}</td><td>${due(i.sla)}</td><td>${i.reporters_count || 1}</td><td>${esc(i.fixed_in || "")}</td></tr>`;
    el.innerHTML = `<h2>Инциденты</h2>
      <p class="hint">Инцидент – сбой у многих сразу или без обхода: основная заявка S1, остальные – её дубли.
      Во время – «Сейчас известно» на странице продукта; после – разбор в комментарии основной заявки (шаблон в карточке).</p>
      <div class="cards"><div><b>${open.length}</b><span>открытых S1</span></div>
      <div><b>${open.filter((i) => i.sla?.overdue).length}</b><span>из них просрочено</span></div>
      <div><b>${done.length}</b><span>решено S1</span></div></div>
      <h3>Открытые</h3><table><thead><tr><th>Заявка</th><th>Продукт</th><th>Статус</th><th>Срок</th><th>Авторов</th><th>Исправлено в</th></tr></thead>
      <tbody>${open.map(row).join("") || "<tr><td colspan=6 class='hint'>нет</td></tr>"}</tbody></table>
      <h3>Решённые</h3><table><thead><tr><th>Заявка</th><th>Продукт</th><th>Статус</th><th>Срок</th><th>Авторов</th><th>Исправлено в</th></tr></thead>
      <tbody>${done.map(row).join("") || "<tr><td colspan=6 class='hint'>нет</td></tr>"}</tbody></table>`;
    el.querySelectorAll("tr[data-id]").forEach((tr) => tr.onclick = () => openIssue(tr.dataset.id));
  } catch (e) { el.innerHTML = `<p class="late">${esc(e.message)}</p>`; }
}

async function loadStats(days = 30) {
  const el = $("#stats");
  el.innerHTML = "<p class='hint'>загрузка…</p>";
  try {
    const s = await api(`/api/stats?days=${days}`);
    const pct = (x) => x == null ? "—" : `${Math.round(x * 100)}%`;
    const hrs = (x) => x == null ? "—" : x < 48 ? `${x} ч` : `${Math.round(x / 24)} дн`;
    const bars = (title, obj) => {
      const max = Math.max(1, ...Object.values(obj));
      return `<div class="bars"><h4>${title}</h4>${Object.entries(obj).map(([k, v]) =>
        `<div class="b"><span>${esc(k)}</span><i style="width:${Math.round(v / max * 100)}%"></i><span>${v}</span></div>`).join("") || "<span class='hint'>нет</span>"}</div>`;
    };
    el.innerHTML = `<h2>Метрики за ${s.period_days} дней <button data-days="7">7</button> <button data-days="30">30</button> <button data-days="90">90</button></h2>
      <div class="cards">
        <div><b>${s.created}</b><span>пришло заявок (дублей ${s.duplicates})</span></div>
        <div><b>${hrs(s.first_response.median_hours)}</b><span>медиана первой реакции</span></div>
        <div><b>${pct(s.first_response.within_sla)}</b><span>реакций в срок (цель ≥ 90%)</span></div>
        <div><b>${hrs(s.resolution.median_hours)}</b><span>медиана решения</span></div>
        <div><b>${pct(s.reopen_rate)}</b><span>переоткрыто (цель ≤ 10%)</span></div>
        <div><b>${s.open_now}</b><span>открыто сейчас</span></div>
        <div><b class="${Object.keys(s.overdue_now).length ? "late" : ""}">${Object.values(s.overdue_now).reduce((a, b) => a + b, 0)}</b><span>просрочено сейчас</span></div>
      </div>
      ${bars("По частям продукта", s.by_component)}${bars("По версиям", s.by_version)}
      ${bars("По серьёзности", s.by_severity)}${bars("По статусу", s.by_status)}
      <p class="hint">Время реакции и решения считается для заявок, пришедших после 25.11.2026.</p>`;
    el.querySelectorAll("[data-days]").forEach((b) => b.onclick = () => loadStats(b.dataset.days));
  } catch (e) { el.innerHTML = `<p class="late">${esc(e.message)}</p>`; }
}

function show(view) {
  state.view = view;
  document.querySelectorAll("nav button").forEach((b) => b.classList.toggle("on", b.dataset.view === view));
  $("#list").hidden = view !== "queue";
  $("#filters").hidden = view !== "queue";
  $("#stats").hidden = view === "queue";
  document.querySelector("main").style.gridTemplateColumns = view === "queue" ? "" : "1fr" + (state.open ? " 460px" : "");
  if (view === "incidents") loadIncidents();
  if (view === "stats") loadStats();
}

async function start() {
  try {
    state.me = await api("/api/me");
    $("#me").textContent = `${state.me.email}${state.me.org ? " · " + state.me.org : ""}`;
    if (!state.me.tracker) toast("приложению не задан токен трекера", true);
  } catch (e) { toast(e.message, true); }
  document.querySelectorAll("nav button").forEach((b) => b.onclick = () => show(b.dataset.view));
  document.querySelectorAll("#queues li").forEach((li) => li.onclick = () => {
    document.querySelectorAll("#queues li").forEach((x) => x.classList.toggle("on", x === li));
    state.queue = li.dataset.q; loadQueue();
  });
  $("#f-severity").onchange = $("#f-product").onchange = loadQueue;
  $("#search").oninput = renderRows;
  $("#refresh").onclick = loadQueue;
  $("#rows").onclick = (e) => { const tr = e.target.closest("tr[data-id]"); if (tr) openIssue(tr.dataset.id); };
  await loadQueue();
  setInterval(() => state.view === "queue" && loadQueue(), 60000);
}
start();

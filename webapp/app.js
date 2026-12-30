"use strict";
// Имена и группы приходят от пользователей: в разметку попадают только через textContent.
// Скрипт Telegram грузится с telegram.org и может быть недоступен или опоздать, поэтому
// подпись входа берём из адреса сами: без него панель работает, только без родных кнопок.
const initData = new URLSearchParams(location.hash.slice(1)).get("tgWebAppData") || "";
let tg = null;
const app = document.getElementById("app");
const sheet = document.getElementById("sheet");
const DAY = 86400;
const state = { users: [], plans: [], maxDays: 366, maxAccounts: 20, warnDays: 3, filter: "all", query: "", open: null, scroll: 0 };

function el(tag, props, ...kids) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && typeof value !== "string") node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));
  return node;
}

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch("/api" + path, {
      method,
      headers: { Authorization: "tma " + initData, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (e) {
    throw new Error("Нет связи с ботом. Проверь интернет и попробуй ещё раз.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || "Бот ответил ошибкой " + response.status);
  return data;
}

let toastTimer;
function toast(text) {
  const box = document.getElementById("toast");
  box.textContent = text;
  box.classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove("on"), 3500);
}

function ask(text) {
  if (tg && tg.isVersionAtLeast && tg.isVersionAtLeast("6.2")) {
    return new Promise((resolve) => tg.showConfirm(text, resolve));
  }
  return Promise.resolve(window.confirm(text));
}

const fmt = (n) => Number(n).toLocaleString("ru-RU");
const date = (ts) => new Date(ts * 1000).toLocaleDateString("ru-RU",
  { day: "2-digit", month: "2-digit", year: "numeric", timeZone: "Europe/Moscow" });
const daysLeft = (u) => Math.ceil((u.expires_at - Date.now() / 1000) / DAY);
const ending = (u) => u.status === "active" && daysLeft(u) <= state.warnDays;
const nameOf = (u) => u.name || (u.username ? "@" + u.username : "Без имени");
const handle = (u) => (u.username ? "@" + u.username + " · " : "") + u.id;

function badge(u) {
  const [kind, text] = {
    admin: ["", "админ"], listed: ["", "без срока"], none: ["warn", "ждёт доступа"],
    expired: ["bad", "закончилась"],
    active: [ending(u) ? "warn" : "good", u.status === "active" ? daysLeft(u) + " дн" : ""],
  }[u.status];
  return el("span", { class: "badge " + kind }, text);
}

// ─── Список ───────────────────────────────────────────────────────────────

const FILTERS = [
  ["all", "Все", () => true],
  ["none", "Ждут доступа", (u) => u.status === "none"],
  ["active", "С подпиской", (u) => u.status === "active"],
  ["ending", "Заканчиваются", ending],
  ["expired", "Закончились", (u) => u.status === "expired"],
  ["listed", "Без срока", (u) => u.status === "listed" || u.status === "admin"],
];
const ORDER = ["none", "active", "expired", "listed", "admin"];

function userCard(u) {
  return el("button", { class: "card user", onclick: () => openUser(u.id) },
    el("div", { class: "row" },
      el("div", { class: "ava", "aria-hidden": "true" }, [...nameOf(u).replace("@", "")][0].toUpperCase()),
      el("div", { class: "grow" },
        el("b", { class: "cut" }, nameOf(u)),
        el("div", { class: "muted cut" }, (u.plan_title && u.status !== "admin" ? u.plan_title + (u.accounts > 1 ? " ×" + u.accounts : "") + " · " : "") + handle(u))),
      badge(u)),
    u.status === "none" ? null : el("div", { class: "facts muted num" },
      el("span", {}, `Группы ${u.groups}/${u.max_groups}`),
      el("span", {}, `Роликов за 7 дн ${fmt(u.posts)}`),
      u.errors ? el("span", {}, `Ошибок ${fmt(u.errors)}`) : null));
}

function renderList() {
  state.open = null;
  if (tg) tg.BackButton.hide();
  const list = el("div");
  const chips = el("div", { class: "chips" });
  const draw = () => {
    chips.replaceChildren(...FILTERS.map(([code, title, test]) => {
      const count = state.users.filter(test).length;
      return (count || code === "all" || code === state.filter) ? el("button", {
        class: "chip num", "aria-pressed": String(state.filter === code),
        onclick: () => { state.filter = code; draw(); },
      }, `${title} ${count}`) : null;
    }).filter(Boolean));
    const test = FILTERS.find((f) => f[0] === state.filter)[2];
    const q = state.query.trim().toLowerCase().replace(/^@/, "");
    const found = state.users.filter(test)
      .filter((u) => !q || `${u.name || ""} ${u.username || ""} ${u.id}`.toLowerCase().includes(q))
      .sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status)
        || (a.expires_at || 0) - (b.expires_at || 0) || nameOf(a).localeCompare(nameOf(b), "ru"));
    list.replaceChildren(...(found.length ? found.map(userCard) : [emptyList(q)]));
  };
  app.replaceChildren(
    el("div", { class: "row" }, el("h1", { class: "grow" }, "Пользователи"),
      el("button", { class: "chip", onclick: () => openGrant(null) }, "Выдать по ID")),
    el("input", { class: "search", type: "search", placeholder: "Имя, @ник или ID", "aria-label": "Поиск",
      value: state.query, oninput: (e) => { state.query = e.target.value; draw(); } }),
    chips, list);
  draw();
  window.scrollTo(0, state.scroll);
}

function emptyList(q) {
  return el("div", { class: "empty muted" }, q
    ? "Никого не нашлось. Можно выдать подписку по ID кнопкой вверху."
    : "Здесь пока никого. Пользователь появится, когда нажмёт /start в боте.");
}

// ─── Карточка пользователя ────────────────────────────────────────────────

async function openUser(id) {
  if (state.open === null) state.scroll = window.scrollY;
  state.open = id;
  if (tg) tg.BackButton.show();
  const known = state.users.find((u) => u.id === id);
  app.replaceChildren(el("h1", {}, known ? nameOf(known) : String(id)), el("p", { class: "muted" }, "Загружаю…"));
  window.scrollTo(0, 0);
  try {
    const user = await api("/users/" + id);
    if (state.open === id) renderUser(user);
  } catch (e) {
    if (state.open === id) renderError(e, () => openUser(id));
  }
}

function subscriptionCard(u) {
  const text = {
    admin: "Администратор: без срока и лимитов тарифа.",
    listed: "Доступ через белый список, без срока. Если выдать подписку, дальше доступ будет зависеть только от неё.",
    none: "Доступа нет. Выдай подписку, и бот напишет пользователю сам.",
    expired: `Закончилась ${u.expires_at ? date(u.expires_at) : ""}. Публикации остановлены, группы и правила сохранены.`,
    active: `До ${u.expires_at ? date(u.expires_at) : ""}. VK-аккаунтов: ${u.vk_accounts} из ${u.accounts}. Роликов в день на группу: до ${u.videos_per_day}.`,
  }[u.status];
  return el("section", { class: "card" },
    el("div", { class: "row" },
      el("h2", { class: "grow" }, u.plan_title && u.status !== "admin" ? `Подписка «${u.plan_title}»` : "Доступ"), badge(u)),
    el("p", { class: "muted" }, text),
    u.status === "admin" ? null : el("button", { class: "btn", onclick: () => openGrant(u) },
      u.status === "active" ? "Продлить или сменить" : "Выдать подписку"),
    u.status === "active" ? el("button", { class: "btn danger", onclick: (e) => revoke(u, e.currentTarget) }, "Отключить") : null);
}

function referralCard(u) {
  const r = u.referral;
  if (u.status === "admin") return null;
  const partner = r.partner !== null;
  const field = el("input", { class: "field num", inputmode: "numeric", value: String(r.partner ?? r.default_percent), "aria-label": "Процент партнёра" });
  const set = (percent, button) => busy(button, "Сохраняю…", async () => {
    const result = await api(`/users/${u.id}/partner`, "POST", { percent });
    toast(result.notified ? "Сохранено, пользователь предупреждён" : "Сохранено, но сообщение не доставлено");
    openUser(u.id);
  });
  const save = (e) => {
    if (!/^\d{1,2}$/.test(field.value.trim())) { toast("Процент — число от 1 до 50"); field.focus(); return; }
    set(Number(field.value), e.currentTarget);
  };
  return el("section", { class: "card" },
    el("h2", {}, partner ? `Партнёр: ${r.partner}% деньгами` : `Рефералка: скидка ${r.percent}%`),
    el("p", { class: "muted" }, `Пригласил ${r.invited}, засчитано ${r.active}.`
      + (partner || r.cash || r.hold ? ` К выплате ${fmt(r.cash)} ₽, ждут срока ${fmt(r.hold)} ₽, выплачено ${fmt(r.paid)} ₽.` : "")
      + (r.referrer ? ` Его пригласил ${r.referrer}.` : "")),
    r.cheat ? el("p", { class: "muted" }, `🚫 Похожи на вторые аккаунты: ${r.cheat}, не засчитаны.`) : null,
    r.twins.length ? el("p", { class: "muted" }, `⚠️ Те же группы VK у id ${r.twins.join(", ")}.`) : null,
    el("p", { class: "label" }, "Выплаты деньгами, %"),
    el("div", { class: "days pay" }, field, el("button", { class: "chip", onclick: save }, partner ? "Изменить" : "Сделать партнёром"),
      partner ? el("button", { class: "chip", onclick: (e) => set(null, e.currentTarget) }, "Убрать выплаты") : null));
}

function chartCard(u) {
  const max = Math.max(1, ...u.days.map((d) => d.posts));
  const total = u.days.reduce((sum, d) => sum + d.posts, 0);
  const day = (s) => s.slice(8) + "." + s.slice(5, 7);
  const note = el("span", { class: "muted num" }, `всего ${fmt(total)}`);
  const bars = el("div", { class: "bars" }, u.days.map((d) => {
    const bar = el("i", { class: d.posts ? "" : "zero" });
    bar.style.height = (d.posts / max) * 100 + "%";
    return el("button", { "aria-label": `${day(d.day)}: ${d.posts}`, "aria-pressed": "false",
      onclick: (e) => {
        for (const b of bars.children) b.setAttribute("aria-pressed", String(b === e.currentTarget));
        note.textContent = `${day(d.day)} — ${d.posts}`;
      } }, bar);
  }));
  return el("section", { class: "card" },
    el("div", { class: "row" }, el("h2", { class: "grow" }, "Ролики за 30 дней"), note), bars,
    el("div", { class: "axis muted num" }, el("span", {}, day(u.days[0].day)), el("span", {}, "сегодня")));
}

function listCard(title, items) {
  return items.length ? el("section", { class: "card" }, el("h2", {}, title), items) : null;
}

function renderUser(u) {
  const platforms = { tiktok: "TikTok", youtube: "YouTube Shorts", youtube_videos: "YouTube", db: "готовая база" };
  app.replaceChildren(...[
    tg ? null : el("button", { class: "muted", onclick: back }, "← Назад"),
    el("h1", {}, nameOf(u)),
    el("div", { class: "muted" }, handle(u) + (u.last_seen ? " · последний визит " + date(u.last_seen) : "")),
    u.status === "admin" ? null : el("div", { class: "muted" }, u.terms_at ? "Соглашение принял " + date(u.terms_at) : "Соглашение ещё не принял"),
    subscriptionCard(u),
    referralCard(u),
    el("section", { class: "card stats num" },
      el("div", {}, el("strong", {}, `${u.groups}/${u.max_groups}`), el("span", { class: "muted" }, "групп")),
      el("div", {}, el("strong", {}, fmt(u.posts)), el("span", { class: "muted" }, "роликов, 7 дн")),
      el("div", {}, el("strong", {}, fmt(u.errors)), el("span", { class: "muted" }, "ошибок, 7 дн"))),
    u.groups || u.rules ? chartCard(u) : null,
    listCard("Группы", u.group_list.map((g) => el("div", { class: "item" },
      el("div", { class: "grow" }, el("div", { class: "cut" }, g.name),
        el("div", { class: "muted num" }, g.over_limit ? "сверх лимита, не публикуется" : [
          g.members === null ? "подписчики ещё не сняты" : fmt(g.members) + " подписчиков",
          g.growth ? (g.growth > 0 ? "+" : "") + fmt(g.growth) + " за 7 дн" : null].filter(Boolean).join(" · "))),
      el("span", { class: "muted num" }, `${g.posts} за 7 дн`)))),
    listCard("Источники", u.source_list.map((s) => el("div", { class: "item" },
      el("div", { class: "grow cut" }, s.name),
      el("span", { class: "muted cut" }, (platforms[s.platform] || s.platform) + (s.account ? " · " + s.account : ""))))),
    listCard("Оплаты", u.payments.map((p) => el("div", { class: "item" },
      el("div", { class: "grow" }, `${date(p.at)} · №${p.id}` + (p.cancelled ? " · отменён" : "")),
      el("span", { class: "num" }, fmt(p.amount) + " ₽")))),
    listCard("Причины ошибок за 7 дней", u.error_reasons.map(([name, n]) => el("div", { class: "item" },
      el("div", { class: "grow cut" }, name), el("span", { class: "num" }, fmt(n))))),
    el("section", { class: "card" }, el("h2", {}, "Отчёт"),
      el("p", { class: "muted" }, "PDF по группам этого пользователя придёт тебе в чат с ботом."),
      el("button", { class: "btn soft", onclick: (e) => sendReport(u, e.currentTarget) }, "Запросить отчёт")),
  ].filter(Boolean));
}

function renderError(error, retry) {
  app.replaceChildren(el("div", { class: "empty" }, el("p", {}, error.message),
    el("button", { class: "btn soft", onclick: retry }, "Повторить")));
}

async function busy(button, text, action) {
  const label = button.textContent;
  button.disabled = true;
  button.textContent = text;
  try {
    return await action();
  } catch (e) {
    toast(e.message);
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
}

function sendReport(u, button) {
  return busy(button, "Собираю отчёт…", async () => {
    await api(`/users/${u.id}/report`, "POST");
    toast("Отчёт отправлен в чат с ботом");
  });
}

async function revoke(u, button) {
  if (!(await ask(`Отключить подписку: ${nameOf(u)}? Публикации остановятся сразу.`))) return;
  await busy(button, "Отключаю…", async () => {
    await api(`/users/${u.id}/subscription`, "DELETE");
    toast("Подписка отключена");
    await refresh();
    openUser(u.id);
  });
}

// ─── Выдача подписки ──────────────────────────────────────────────────────

function openGrant(user) {
  const active = Boolean(user) && user.status === "active";
  let plan = active && state.plans.some((p) => p.code === user.plan) ? user.plan : state.plans[0].code;
  let days = active ? 30 : 3;
  let accounts = user && user.accounts ? user.accounts : 1;
  const choices = active ? [0, 7, 30, 90] : [3, 7, 30, 90];
  const idField = el("input", { class: "field", inputmode: "numeric", placeholder: "Например 123456789", "aria-label": "Telegram ID" });
  const plans = el("div"), dayRow = el("div", { class: "days" }), until = el("p", { class: "until muted" });
  const custom = el("input", { class: "field num", inputmode: "numeric", placeholder: "Дней", "aria-label": "Другой срок в днях",
    oninput: () => { days = /^\d+$/.test(custom.value) ? Number(custom.value) : NaN; draw(); } });
  const amountField = el("input", { class: "field num", inputmode: "numeric", placeholder: "0", "aria-label": "Получено рублей" });
  const amountHint = el("button", { class: "chip num wrap", onclick: () => { amountField.value = amountHint.dataset.amount || ""; } });
  let quoteNo = 0;
  async function drawQuote(ok) {
    const no = ++quoteNo;
    amountHint.hidden = true;
    if (!ok) return;
    const typed = user ? String(user.id) : idField.value.trim();
    const id = /^[1-9]\d{0,14}$/.test(typed) ? typed : "0";
    const q = await api(`/users/${id}/quote?plan=${plan}&days=${days}&accounts=${accounts}`).catch(() => null);
    if (no !== quoteNo || !q || !q.amount) return;   // пока ждали, выбрали другое
    amountHint.dataset.amount = q.amount;
    amountHint.textContent = `По тарифу ${fmt(q.amount)} ₽` + (q.discount ? `, скидка ${fmt(q.discount)} ₽` : "") + (q.warning ? `. ⚠️ ${q.warning}` : "");
    amountHint.hidden = false;
  }
  idField.addEventListener("change", draw);
  const accountsText = el("b", { class: "num", "aria-live": "polite" });
  const step = (text, label, delta) => el("button", { class: "chip", "aria-label": label, onclick: () => {
    accounts = Math.min(state.maxAccounts, Math.max(1, accounts + delta)); draw(); } }, text);
  const accountRow = el("div", { class: "days" }, step("−", "Меньше аккаунтов", -1), accountsText, step("+", "Больше аккаунтов", 1));
  const submit = el("button", { class: "btn", onclick: save }, active ? "Сохранить" : "Выдать подписку");

  function draw() {
    plans.replaceChildren(...state.plans.map((p) => el("button", {
      class: "plan", "aria-pressed": String(p.code === plan), onclick: () => { plan = p.code; draw(); } },
      el("b", { class: "grow" }, p.title),
      el("span", { class: "muted num" }, `${p.max_groups} гр. · ${p.price ? fmt(p.price) + " ₽" : "бесплатно"}`))));
    const chips = choices.map((d) => el("button", {
      class: "chip num", "aria-pressed": String(!custom.value && d === days),
      onclick: () => { days = d; custom.value = ""; draw(); } }, d ? d + " дн" : "Без продления"));
    if (custom.parentNode !== dayRow) dayRow.append(custom);
    dayRow.querySelectorAll(".chip").forEach((c) => c.remove());
    custom.before(...chips);   // поле не пересоздаём, иначе теряется фокус при вводе
    const ok = days >= (active ? 0 : 1) && days <= state.maxDays;
    submit.disabled = !ok;
    accountsText.textContent = accounts === 1 ? "1 аккаунт" : `${accounts} акк., цена ×${accounts}`;
    const base = active ? user.expires_at : Date.now() / 1000;
    until.textContent = ok ? `Будет действовать до ${date(base + days * DAY)}` + (active && days ? ", дни добавятся к остатку" : "")
      : `Срок — от 1 до ${state.maxDays} дней`;
    drawQuote(ok);
  }

  async function save() {
    const id = user ? String(user.id) : idField.value.trim();
    if (!/^[1-9]\d{0,14}$/.test(id)) { toast("Telegram ID — это число"); idField.focus(); return; }
    const amount = amountField.value.replace(/\s/g, "") || "0";
    if (!/^\d{1,7}$/.test(amount)) { toast("Сумма — целое число рублей"); amountField.focus(); return; }
    await busy(submit, "Сохраняю…", async () => {
      const result = await api(`/users/${id}/subscription`, "POST", { plan, days, accounts, amount: Number(amount) });
      closeSheet();
      toast(result.notified ? "Подписка выдана, пользователь предупреждён"
        : "Подписка выдана, но сообщение не дошло: пусть нажмёт /start в боте");
      await refresh();
      openUser(Number(id));
    });
  }

  draw();
  sheet.replaceChildren(el("div", { class: "panel", role: "dialog", "aria-modal": "true", "aria-label": "Подписка" },
    el("h1", {}, user ? nameOf(user) : "Подписка по ID"),
    user ? null : el("p", { class: "label" }, "Telegram ID"), user ? null : idField,
    el("p", { class: "label" }, "Тариф"), plans, el("p", { class: "label" }, "VK-аккаунтов оплачено"), accountRow,
    el("p", { class: "label" }, active ? "Продлить на" : "Срок"), dayRow, until,
    el("p", { class: "label" }, "Получено, ₽ (пусто, если не платил)"), el("div", { class: "days pay" }, amountField, amountHint),
    submit, el("button", { class: "btn soft", onclick: closeSheet }, "Отмена")));
  sheet.hidden = false;
  if (tg) tg.BackButton.show();
}

function closeSheet() {
  sheet.hidden = true;
  if (tg && state.open === null) tg.BackButton.hide();
}

function back() {
  if (!sheet.hidden) closeSheet(); else renderList();
}

// ─── Запуск ───────────────────────────────────────────────────────────────

async function refresh() {
  const data = await api("/users");
  Object.assign(state, { users: data.users, plans: data.plans, maxDays: data.max_days, maxAccounts: data.max_accounts, warnDays: data.warn_days });
}

async function start() {
  app.replaceChildren(el("p", { class: "empty muted" }, "Загружаю…"));
  try {
    await refresh();
    renderList();
    const wanted = Number(new URLSearchParams(location.search).get("u"));
    if (state.users.some((u) => u.id === wanted)) openUser(wanted);
  } catch (e) {
    renderError(e, start);
  }
}

function connectTelegram() {
  if (tg || !initData || !window.Telegram || !window.Telegram.WebApp) return;
  tg = window.Telegram.WebApp;
  tg.ready();
  tg.expand();
  tg.BackButton.onClick(back);
  if (state.open !== null || !sheet.hidden) tg.BackButton.show();
}
document.getElementById("tg-script").addEventListener("load", connectTelegram);
connectTelegram();
sheet.addEventListener("click", (e) => { if (e.target === sheet) closeSheet(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !sheet.hidden) closeSheet(); });
start();

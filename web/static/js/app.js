// Вход, смена пароля, вкладки по правам и переключение разделов.
import * as api from "./api.js";
import { el, modal, field, toast, guard } from "./ui.js";
import * as bays from "./bays.js";
import * as archive from "./archive.js";
import * as devices from "./devices.js";
import * as staff from "./staff.js";
import * as log from "./log.js";
import * as settings from "./settings.js";
import * as users from "./users.js";

const ICONS = {
  bays: "M3 3h8v8H3zM13 3h8v8h-8zM3 13h8v8H3zM13 13h8v8h-8z",
  archive: "M3 5h18v14H3zM10 9l5 3-5 3z",
  log: "M5 6h14M5 12h14M5 18h9",
  devices: "M7 3h10v18H7zM11 17.5h2",
  staff: "M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM2 21c0-4 3-6 7-6s7 2 7 6M16 3.5a4 4 0 0 1 0 7.5M22 21c0-3-1.5-5-4-5.7",
  settings: "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1",
  users: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21c0-4 4-6 8-6s8 2 8 6",
  more: "M5 12h.01M12 12h.01M19 12h.01",
};
const SECTIONS = [
  { id: "bays", title: "Гнёзда", perm: "view", mod: bays, phone: true },
  { id: "archive", title: "Архив", perm: "view", mod: archive, phone: true },
  { id: "devices", title: "Устройства", perm: "devices", mod: devices },
  { id: "staff", title: "Сотрудники", perm: "staff", mod: staff },
  { id: "log", title: "Журнал", perm: "journal", mod: log, phone: true },
  { id: "settings", title: "Настройки", perm: "settings", mod: settings },
  { id: "users", title: "Пользователи", perm: "users", mod: users },
];

const $ = (id) => document.getElementById(id);
const ctx = { me: null, names: {}, can: (perm) => !!ctx.me && ctx.me.permissions.includes(perm) };
let current = null;
let cleanup = null;

function show(screen) {
  for (const id of ["login", "change", "panel"]) $(id).hidden = id !== screen;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", name === "more" ? "4" : "2");
  svg.setAttribute("stroke-linecap", "round");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[name]);
  svg.append(path);
  return svg;
}

function allowed() {
  return SECTIONS.filter((s) => ctx.can(s.perm));
}

// Подложки, которые переезжают к выбранному разделу: сбоку и в нижней полосе.
function movePill() {
  const tab = document.querySelector(`.tab[data-id="${current}"]`);
  if (tab) $("pill").style.transform = `translateY(${tab.offsetTop}px)`;
  const on = $("ptabs").querySelector("button.on");
  const thumb = $("ptabs").querySelector(".thumb");
  if (on && thumb) {
    thumb.style.width = `${on.offsetWidth}px`;
    thumb.style.transform = `translateX(${on.offsetLeft}px)`;
  }
}

function open(id) {
  const section = allowed().find((s) => s.id === id) || allowed()[0];
  if (!section) return;
  if (cleanup) cleanup();
  current = section.id;
  location.hash = section.id;
  document.querySelectorAll("[data-id]").forEach((b) => b.classList.toggle("on", b.dataset.id === current));
  const more = $("ptabs").querySelector("[data-more]");
  if (more) more.classList.toggle("on", !document.querySelector(`.ptabs [data-id="${current}"]`));
  $("desk").textContent = section.title;
  movePill();
  const view = $("view");
  view.replaceChildren();
  view.scrollTop = 0;
  cleanup = section.mod.mount(view, ctx) || null;
}

function buildNav() {
  const tabs = $("tabs");
  tabs.querySelectorAll(".tab").forEach((t) => t.remove());
  const list = allowed();
  for (const s of list) {
    tabs.append(el("button", { class: "tab", type: "button", "data-id": s.id, onclick: () => open(s.id) }, icon(s.id), s.title));
  }
  const phone = list.filter((s) => s.phone);
  const rest = list.filter((s) => !s.phone);
  $("ptabs").replaceChildren(el("span", { class: "thumb" }),
    ...phone.map((s) => el("button", { type: "button", "data-id": s.id, onclick: () => open(s.id) }, icon(s.id), s.title)),
    el("button", { type: "button", "data-more": "1", onclick: () => moreMenu(rest) }, icon("more"), "Ещё"));
}

function moreMenu(rest) {
  const close = () => document.querySelector(".backdrop")?.remove();
  modal("Разделы", el("div", { class: "row" },
    rest.map((s) => el("button", { class: "btn ghost", type: "button", onclick: () => { close(); open(s.id); } }, s.title)),
    el("button", { class: "btn ghost", type: "button", onclick: () => { close(); changePassword(); } }, "Сменить пароль"),
    el("button", { class: "btn danger", type: "button", onclick: () => { close(); logout(); } }, "Выйти")),
  [{ label: "Закрыть", kind: "ghost" }]);
}

function enterPanel() {
  const me = ctx.me;
  $("whoName").textContent = me.full_name || me.login;
  $("whoInitial").textContent = (me.full_name || me.login).trim().charAt(0).toUpperCase();
  show("panel");
  buildNav();
  open(location.hash.slice(1));
}

async function start() {
  try {
    const data = await api.get("/api/me");
    ctx.me = data.user;
    ctx.names = data.permissions;
    if (ctx.me.must_change) { show("change"); $("oldPass").focus(); } else enterPanel();
  } catch {
    show("login");
    $("loginName").focus();
  }
}

async function logout() {
  await api.post("/api/logout").catch(() => {});
  if (cleanup) cleanup();
  cleanup = null;
  ctx.me = null;
  $("loginPass").value = "";
  show("login");
}

function changePassword() {
  const old = el("input", { type: "password", autocomplete: "current-password" });
  const fresh = el("input", { type: "password", autocomplete: "new-password", minLength: 8 });
  modal("Смена пароля", el("div", { class: "row" }, field("Текущий пароль", old), field("Новый пароль", fresh)), [
    { label: "Отмена", kind: "ghost" },
    { label: "Сменить", action: async () => { await api.post("/api/password", { old: old.value, new: fresh.value }); toast("Пароль изменён"); } }]);
}

api.onUnauthorized(() => {
  if (cleanup) cleanup();
  cleanup = null;
  show("login");
});

$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("loginError").textContent = "";
  try {
    const data = await api.post("/api/login", { login: $("loginName").value.trim(), password: $("loginPass").value });
    ctx.me = data.user;
    $("loginPass").value = "";
    await start();
  } catch (err) {
    $("loginError").textContent = err.message;
  }
});

$("changeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  $("changeError").textContent = "";
  if ($("newPass").value !== $("newPass2").value) {
    $("changeError").textContent = "Новые пароли не совпадают";
    return;
  }
  try {
    await api.post("/api/password", { old: $("oldPass").value, new: $("newPass").value });
    for (const id of ["oldPass", "newPass", "newPass2"]) $(id).value = "";
    await start();
  } catch (err) {
    $("changeError").textContent = err.message;
  }
});

$("changeLogout").addEventListener("click", logout);
$("logout").addEventListener("click", logout);
$("whoAva").addEventListener("click", changePassword);
window.addEventListener("resize", movePill);
window.addEventListener("hashchange", () => { if (ctx.me && location.hash.slice(1) !== current) open(location.hash.slice(1)); });
guard(start());

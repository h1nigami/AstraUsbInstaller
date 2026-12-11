// Журнал действий пользователей: только чтение.
import * as api from "./api.js";
import { el, page, field, fmtDate, guard } from "./ui.js";

const ACTIONS = {
  login: "Вход", login_failed: "Неудачный вход", view_file: "Просмотр", download: "Скачивание", zip: "Скачивание zip",
  comment: "Комментарий", keep: "Отметка «не стирать»", unkeep: "Снятие отметки", delete: "Стирание",
  device_rename: "Имя регистратора", device_assign: "Сотрудник регистратора", device_clean: "Стирание видео регистратора",
  staff_create: "Новый сотрудник", staff_update: "Изменение сотрудника", staff_delete: "Удаление сотрудника",
  settings: "Настройки", user_create: "Новый пользователь", user_update: "Изменение пользователя",
  password_reset: "Сброс пароля", password_change: "Смена пароля",
};

export function mount(view) {
  const login = el("input", { placeholder: "Все" });
  const since = el("input", { type: "date" });
  const until = el("input", { type: "date" });
  const body = el("tbody");
  view.append(page(
    el("form", { class: "card filters", onsubmit: (e) => { e.preventDefault(); load(); } },
      field("Пользователь", login), field("С", since), field("По", until),
      el("button", { class: "btn", type: "submit" }, "Показать")),
    el("div", { class: "scroll" }, el("table", { class: "tbl" },
      el("thead", {}, el("tr", {}, ["Время", "Пользователь", "Адрес", "Действие", "Объект", "Подробности"].map((h) => el("th", {}, h)))),
      body))));

  async function load() {
    const data = await guard(api.get("/api/audit", {
      login: login.value.trim(), since: since.value && `${since.value}T00:00:00`, until: until.value && `${until.value}T23:59:59` }));
    if (!data) return;
    body.replaceChildren(...(data.entries.length ? data.entries.map((e) => el("tr", {},
      el("td", {}, fmtDate(e.at)), el("td", {}, el("b", {}, e.login)), el("td", { class: "muted" }, e.ip),
      el("td", { class: e.action === "login_failed" || e.action === "delete" ? "state-off" : "" }, ACTIONS[e.action] || e.action),
      el("td", {}, e.target), el("td", { class: "muted" }, e.details)))
      : [el("tr", {}, el("td", { colSpan: 6, class: "empty" }, "За выбранный период действий нет"))]));
  }
  load();
}

// Пользователи панели: права галочками, отключение, сброс пароля.
import * as api from "./api.js";
import { el, page, field, modal, guard, toast } from "./ui.js";

export function mount(view, ctx) {
  const body = el("tbody");
  view.append(page(el("div", { class: "card" },
    el("div", { class: "row" }, el("h2", {}, "Пользователи"), el("span", { class: "sp" }),
      el("button", { class: "btn", type: "button", onclick: () => edit(null) }, "Добавить пользователя")),
    el("div", { class: "scroll" }, el("table", { class: "tbl" },
      el("thead", {}, el("tr", {}, ["Логин", "ФИО", "Права", "Состояние", ""].map((h) => el("th", {}, h)))), body)))));

  async function edit(user) {
    const login = el("input", { value: user?.login || "", disabled: !!user, autocomplete: "off" });
    const name = el("input", { value: user?.full_name || "" });
    const password = el("input", { type: "password", autocomplete: "new-password", minLength: 8 });
    const active = el("input", { type: "checkbox", checked: user ? user.active : true });
    const boxes = Object.entries(ctx.names).map(([code, title]) => {
      const box = el("input", { type: "checkbox", value: code, checked: user ? user.permissions.includes(code) : code === "view" });
      return el("label", { class: "check" }, box, title);
    });
    const body = el("div", {},
      el("div", { class: "row" }, field("Логин", login), field("ФИО", name)),
      !user && field("Начальный пароль (не короче 8 символов, при входе потребуется сменить)", password),
      el("h3", {}, "Права"), el("div", { class: "perms" }, boxes),
      user && el("label", { class: "check" }, active, "Учётная запись активна"));
    const value = () => ({ id: user?.id ?? null, expected: user, login: login.value.trim(), full_name: name.value.trim(), password: password.value,
      active: active.checked, permissions: boxes.map((b) => b.firstChild).filter((b) => b.checked).map((b) => b.value) });
    const ok = await modal(user ? `Пользователь ${user.login}` : "Новый пользователь", body, [
      { label: "Отмена", kind: "ghost" },
      { label: "Сохранить", action: () => api.post("/api/users", value()) }]);
    if (ok) toast("Сохранено");
    if (ok || user) load();
  }

  async function reset(user) {
    const password = el("input", { type: "password", autocomplete: "new-password", minLength: 8 });
    const ok = await modal(`Сброс пароля: ${user.login}`, el("div", {},
      el("p", { class: "muted" }, "Пользователь войдёт с этим паролем и сразу должен будет сменить его."),
      field("Новый пароль", password)), [
      { label: "Отмена", kind: "ghost" },
      { label: "Сбросить", kind: "danger", action: () => api.post("/api/users/reset", { id: user.id, password: password.value }) }]);
    if (ok) toast("Пароль сброшен");
  }

  async function load() {
    const data = await guard(api.get("/api/users"));
    if (!data) return;
    body.replaceChildren(...data.users.map((u) => el("tr", {},
      el("td", {}, el("b", {}, u.login)), el("td", {}, u.full_name),
      el("td", {}, u.permissions.map((p) => el("span", { class: "chip" }, ctx.names[p] || p))),
      el("td", { class: u.active ? "" : "state-off" }, u.active ? (u.must_change ? "Ждёт смены пароля" : "Активен") : "Отключён"),
      el("td", { class: "actions" },
        el("button", { class: "btn small ghost", type: "button", onclick: () => edit(u) }, "Изменить"),
        el("button", { class: "btn small ghost", type: "button", onclick: () => reset(u) }, "Сбросить пароль")))));
  }
  load();
}

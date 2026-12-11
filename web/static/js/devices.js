// Регистраторы: имя, закреплённый сотрудник, стирание видео.
import * as api from "./api.js";
import { el, fmtDate, page, confirmDialog, guard, toast, fmtSize } from "./ui.js";

export function mount(view, ctx) {
  const body = el("tbody");
  view.append(page(el("div", { class: "card" }, el("h2", {}, "Регистраторы"),
    el("div", { class: "scroll" }, el("table", { class: "tbl" },
      el("thead", {}, el("tr", {}, ["Номер", "Имя", "Сотрудник", "Серийный", "Последний раз", ""].map((h) => el("th", {}, h)))),
      body)))));

  async function load() {
    const data = await guard(api.get("/api/devices"));
    if (!data) return;
    if (!data.devices.length) {
      body.replaceChildren(el("tr", {}, el("td", { colSpan: 6, class: "empty" }, "Регистраторы появятся после первого подключения")));
      return;
    }
    body.replaceChildren(...data.devices.map((d) => {
      const edit = ctx.can("devices");
      const name = edit ? el("input", { value: d.name, maxLength: 64, placeholder: "Без имени" }) : d.name;
      const who = edit
        ? el("select", {}, el("option", { value: "" }, "Не назначен"),
          data.staff.map((e) => el("option", { value: e.id, selected: e.id === d.employee_id },
            `${e.full_name}${e.department ? `, ${e.department}` : ""}`)))
        : d.person;
      const save = edit && el("button", { class: "btn small", type: "button", onclick: async () => {
        await guard(api.post("/api/devices/rename", { id: d.id, name: name.value }));
        await guard(api.post("/api/devices/assign", { id: d.id, employee_id: who.value ? Number(who.value) : null }), "Сохранено");
      } }, "Сохранить");
      const clean = ctx.can("delete") && el("button", { class: "btn small danger", type: "button", onclick: async () => {
        if (!await confirmDialog("Стереть видео регистратора?", `Все видео регистратора № ${d.id} в архиве будут стёрты, кроме отмеченных «не стирать». Восстановить их будет нельзя.`, "Стереть", true)) return;
        const res = await guard(api.post("/api/devices/clean", { id: d.id }));
        if (res) toast(`Стёрто видео: ${res.deleted}, освобождено ${fmtSize(res.freed)}`);
      } }, "Стереть видео");
      return el("tr", {}, el("td", {}, el("b", {}, `№ ${d.id}`)), el("td", {}, name), el("td", {}, who),
        el("td", { class: "muted" }, d.serial), el("td", {}, fmtDate(d.last_seen)), el("td", { class: "actions" }, save, clean));
    }));
  }
  load();
}

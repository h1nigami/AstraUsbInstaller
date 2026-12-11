// Справочник сотрудников: ФИО, табельный номер, подразделение.
import * as api from "./api.js";
import { el, page, field, modal, confirmDialog, guard } from "./ui.js";

function editor(employee) {
  const name = el("input", { value: employee?.full_name || "", required: true });
  const tab = el("input", { value: employee?.tab_no || "" });
  const dep = el("input", { value: employee?.department || "", list: "departments" });
  return { inputs: el("div", { class: "row" }, field("ФИО", name), field("Табельный номер", tab), field("Подразделение", dep)),
    value: () => ({ id: employee?.id ?? null, full_name: name.value, tab_no: tab.value, department: dep.value }) };
}

export function mount(view) {
  const body = el("tbody");
  const datalist = el("datalist", { id: "departments" });
  view.append(page(datalist, el("div", { class: "card" },
    el("div", { class: "row" }, el("h2", {}, "Сотрудники"), el("span", { class: "sp" }),
      el("button", { class: "btn", type: "button", onclick: () => edit(null) }, "Добавить сотрудника")),
    el("div", { class: "scroll" }, el("table", { class: "tbl" },
      el("thead", {}, el("tr", {}, ["ФИО", "Табельный", "Подразделение", ""].map((h) => el("th", {}, h)))), body)))));

  async function edit(employee) {
    const form = editor(employee);
    const ok = await modal(employee ? "Сотрудник" : "Новый сотрудник", form.inputs, [
      { label: "Отмена", kind: "ghost" },
      { label: "Сохранить", action: () => api.post("/api/staff", form.value()) }]);
    if (ok) load();
  }

  async function load() {
    const data = await guard(api.get("/api/devices"));
    if (!data) return;
    datalist.replaceChildren(...data.departments.map((d) => el("option", { value: d })));
    body.replaceChildren(...(data.staff.length ? data.staff.map((e) => el("tr", {},
      el("td", {}, el("b", {}, e.full_name)), el("td", {}, e.tab_no), el("td", {}, e.department),
      el("td", { class: "actions" },
        el("button", { class: "btn small ghost", type: "button", onclick: () => edit(e) }, "Изменить"),
        el("button", { class: "btn small danger", type: "button", onclick: async () => {
          if (!await confirmDialog("Удалить сотрудника?", `${e.full_name} будет удалён из справочника. Регистраторы останутся без закреплённого сотрудника, записи не пострадают.`, "Удалить", true)) return;
          if (await guard(api.post("/api/staff/delete", { id: e.id }), "Сотрудник удалён") !== undefined) load();
        } }, "Удалить"))))
      : [el("tr", {}, el("td", { colSpan: 4, class: "empty" }, "Справочник пуст. Добавьте сотрудников, чтобы закрепить их за регистраторами."))]));
  }
  load();
}

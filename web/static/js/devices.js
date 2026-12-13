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
      const name = el("input", { value: d.name, maxLength: 64, placeholder: "Без имени" });
      const manual = d.employee_id == null && d.person
        ? el("option", { value: "manual", selected: true }, `${d.person} (вручную)`) : null;
      const who = el("select", {}, manual, el("option", { value: "" }, "Не назначен"),
        data.staff.map((e) => el("option", { value: e.id, selected: e.id === d.employee_id },
          `${e.full_name}${e.department ? `, ${e.department}` : ""}`)));
      let savedName = name.value, assigned = who.value;
      const save = el("button", { class: "btn small", type: "button", onclick: async () => {
        const nextName = name.value.trim(), next = who.value;
        if (nextName === savedName && next === assigned) return;
        save.disabled = name.disabled = who.disabled = true;
        try {
          if (nextName !== savedName) {
            if (await guard(api.post("/api/devices/rename", { id: d.id, name: nextName })) === undefined) return;
            savedName = name.value = nextName;
          }
          if (next !== assigned) {
            const employee_id = next ? Number(next) : null;
            if (await guard(api.post("/api/devices/assign", { id: d.id, employee_id })) === undefined) return;
            manual?.remove();
            assigned = next;
          }
          toast("Сохранено");
        } finally {
          save.disabled = name.disabled = who.disabled = false;
        }
      } }, "Сохранить");
      const clean = ctx.can("delete") && !!data.archive_id && el("button", { class: "btn small danger", type: "button", onclick: async () => {
        if (!await confirmDialog("Стереть видео регистратора?", `Все видео регистратора № ${d.id} в архиве будут стёрты, кроме отмеченных «не стирать». Восстановить их будет нельзя.`, "Стереть", true)) return;
        const res = await guard(api.post("/api/devices/clean", { id: d.id, archive_id: data.archive_id }));
        if (res) toast(`Стёрто видео: ${res.deleted}, освобождено ${fmtSize(res.freed)}`);
      } }, "Стереть видео");
      return el("tr", {}, el("td", {}, el("b", {}, `№ ${d.id}`)), el("td", {}, name), el("td", {}, who),
        el("td", { class: "muted" }, d.serial), el("td", {}, fmtDate(d.last_seen)), el("td", { class: "actions" }, save, clean));
    }));
  }
  load();
}

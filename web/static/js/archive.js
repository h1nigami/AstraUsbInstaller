// Архив: поиск, просмотр, выделение, комментарии, «не стирать», zip и стирание.
import * as api from "./api.js";
import { datePicker } from "./calendar.js";
import { el, fmtSize, fmtDate, field, page, modal, confirmDialog, toast, guard } from "./ui.js";

const isoDay = (d) => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);

export function mount(view, ctx) {
  const today = new Date();
  const f = {
    text: el("input", { type: "search", placeholder: "Имя файла, сотрудник или номер" }),
    device: el("select", {}, el("option", { value: "" }, "Все регистраторы")),
    department: el("select", {}, el("option", { value: "" }, "Все подразделения")),
    from: datePicker(isoDay(new Date(today.getTime() - 6 * 86400000)), days),
    to: datePicker(isoDay(today), days),
    kind: el("select", {}, ["", "Видео", "Фото", "Документы"].map((k) => el("option", { value: k }, k || "Любой тип"))),
    kept: el("input", { type: "checkbox" }),
  };
  const list = el("div", { class: "list" });
  const count = el("b");
  const selbar = el("div", { class: "selbar" }, count, el("span", { class: "sp" }));
  const selected = new Set();
  let rows = [];
  let archiveId, searchId = 0;

  const form = el("form", { class: "card filters", onsubmit: (e) => { e.preventDefault(); search(); } },
    el("label", { class: "grow" }, "Поиск", f.text),
    field("Регистратор", f.device), field("Подразделение", f.department),
    field("С", f.from.input), field("По", f.to.input), field("Тип", f.kind),
    el("label", { class: "check" }, f.kept, "Только «не стирать»"),
    el("button", { class: "btn", type: "submit" }, "Найти"));
  view.append(page(form, list), selbar);

  const buttons = [
    ctx.can("download") && el("button", { class: "btn", type: "button", onclick: downloadZip }, "Скачать zip"),
    ctx.can("comment") && el("button", { class: "btn ghost", type: "button", onclick: comment }, "Комментарий"),
    ctx.can("keep") && el("button", { class: "btn ghost", type: "button", onclick: () => keep(true) }, "Не стирать"),
    ctx.can("keep") && el("button", { class: "btn ghost", type: "button", onclick: () => keep(false) }, "Снять отметку"),
    ctx.can("delete") && el("button", { class: "btn danger", type: "button", onclick: remove }, "Стереть"),
    el("button", { class: "btn ghost", type: "button", onclick: () => { selected.clear(); render(); } }, "Снять выделение"),
  ].filter(Boolean);
  selbar.append(...buttons);

  guard(api.get("/api/archive/filters")).then((data) => {
    if (!data) return;
    for (const d of data.devices) {
      f.device.append(el("option", { value: d.id }, `№ ${d.id}${d.person ? `, ${d.person}` : d.name ? `, ${d.name}` : ""}`));
    }
    for (const dep of data.departments) f.department.append(el("option", { value: dep }, dep));
  });

  // Остальные фильтры те же, что у поиска: в календаре видно, сколько найдётся за день.
  function filters() {
    return { text: f.text.value.trim(), device_id: f.device.value, department: f.department.value,
      kind: f.kind.value, only_kept: f.kept.checked ? "1" : "" };
  }

  async function days(from, to) {
    return (await api.get("/api/days", { ...filters(), date_from: from, date_to: to })).days;
  }

  async function search() {
    const request = ++searchId;
    selected.clear();
    selbar.classList.toggle("on", false);
    list.replaceChildren(el("div", { class: "empty" }, "Ищем…"));
    const data = await guard(api.get("/api/search", { ...filters(), date_from: f.from.value, date_to: f.to.value }));
    if (request !== searchId) return;
    if (!data) { list.replaceChildren(el("div", { class: "empty" }, "Поиск не удался")); return; }
    rows = data.files;
    archiveId = data.archive_id;
    render(data.limit);
  }

  function marks(r, fresh) {
    return el("span", {},
      r.keep && el("span", { class: `tag${fresh ? " new" : ""}` }, "🔒 не стирать"),
      r.comment && el("span", { class: "note" }, `«${r.comment}»`));
  }

  function action(r) {
    if (r.playable) {
      return el("button", { class: "act", type: "button", onclick: (e) => { e.stopPropagation(); viewer(r); } },
        r.ext === ".mp4" || r.ext === ".webm" ? "▶ Смотреть" : "Открыть фото");
    }
    if (!ctx.can("download")) return el("span", { class: "muted" }, "—");
    return el("a", { class: "act dl", href: api.fileUrl(r.key, archiveId, true), onclick: (e) => e.stopPropagation() }, "Скачать");
  }

  function render(limit) {
    if (!rows.length) {
      list.replaceChildren(el("div", { class: "empty" }, "Ничего не найдено. Измените период или условия поиска."));
    } else {
      list.replaceChildren(
        el("div", { class: "head" }, el("span"), el("span", {}, "Файл"), el("span", {}, "Регистратор"),
          el("span", {}, "Записан"), el("span", {}, "Размер"), el("span", {}, "Отметки"), el("span")),
        ...rows.map((r) => {
          const box = el("input", { type: "checkbox", checked: selected.has(r.key), tabIndex: -1, "aria-label": r.filename });
          const toggle = () => { selected.has(r.key) ? selected.delete(r.key) : selected.add(r.key); render(limit); };
          const rec = el("div", { class: `rec${selected.has(r.key) ? " sel" : ""}`, tabIndex: 0, onclick: toggle,
            onkeydown: (e) => { if (e.key === " " || e.key === "Enter") { e.preventDefault(); toggle(); } } },
          box, el("span", { class: "t" }, r.filename),
          el("small", {}, `№ ${r.device_id}${r.person ? `, ${r.person}` : ""}`),
          el("span", {}, fmtDate(r.mtime)), el("span", {}, fmtSize(r.size)), marks(r, r.fresh), action(r));
          return rec;
        }),
        // replaceChildren, в отличие от el(), пишет null текстом «null».
        ...(rows.length >= (limit || 500) ? [el("div", { class: "more" }, `Показаны первые ${rows.length}. Сузьте поиск, чтобы увидеть остальные.`)] : []));
      rows.forEach((r) => delete r.fresh);
    }
    const size = rows.filter((r) => selected.has(r.key)).reduce((s, r) => s + r.size, 0);
    count.textContent = `Выбрано: ${selected.size}, ${fmtSize(size)}`;
    selbar.classList.toggle("on", selected.size > 0);
  }

  function selection() { return { keys: [...selected], archive_id: archiveId }; }

  async function downloadZip() {
    toast("Собираем архив…");
    const blob = await guard(api.postBlob("/api/zip", selection()));
    if (!blob) return;
    const url = URL.createObjectURL(blob);
    el("a", { href: url, download: `bestcam-${isoDay(new Date())}.zip` }).click();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  async function comment() {
    const batch = selection();
    const first = rows.find((r) => r.key === batch.keys[0]);
    const text = el("textarea", { rows: 4, maxLength: 500, value: first?.comment || "" });
    let saved;
    const ok = await modal(`Комментарий к файлам: ${batch.keys.length}`, field("Оставьте поле пустым, чтобы убрать комментарий", text), [
      { label: "Отмена", kind: "ghost" },
      { label: "Сохранить", action: () => {
        saved = text.value.trim();
        return api.post("/api/notes/comment", { ...batch, text: saved });
      } }]);
    if (!ok || archiveId !== batch.archive_id) return;
    rows.forEach((r) => { if (batch.keys.includes(r.key)) r.comment = saved; });
    toast("Комментарий сохранён");
    render();
  }

  async function keep(value) {
    const batch = selection();
    buttons.forEach(b => { b.disabled = true; });
    try {
      if (await guard(api.post("/api/notes/keep", { ...batch, keep: value })) === undefined) return;
    } finally {
      buttons.forEach(b => { b.disabled = false; });
    }
    if (archiveId !== batch.archive_id) return;
    const marked = new Set(batch.keys);
    rows.forEach((r) => { if (marked.has(r.key)) { r.fresh = value && !r.keep; r.keep = value; } });
    toast(value ? `Отмечено «не стирать»: ${marked.size}` : `Отметка снята: ${marked.size}`);
    render();
  }

  async function remove() {
    const batch = selection();
    const kept = rows.filter((r) => selected.has(r.key) && r.keep).length;
    const ok = await confirmDialog("Стереть записи?",
      `Будет стёрто файлов: ${batch.keys.length - kept}. ${kept ? `С отметкой «не стирать» останутся: ${kept}. ` : ""}Восстановить их будет нельзя.`,
      "Стереть", true);
    if (!ok) return;
    const res = await guard(api.post("/api/delete", batch));
    if (!res || archiveId !== batch.archive_id) return;
    toast(`Стёрто: ${res.deleted}${res.kept ? `, пропущено с отметкой: ${res.kept}` : ""}${res.missing ? `, уже не было: ${res.missing}` : ""}${res.failed ? `, не удалось стереть: ${res.failed}` : ""}`);
    search();
  }

  function viewer(r) {
    const id = archiveId;
    const media = r.ext === ".mp4" || r.ext === ".webm"
      ? el("video", { src: api.fileUrl(r.key, id), controls: true, autoplay: true, preload: "metadata" })
      : el("img", { src: api.fileUrl(r.key, id), alt: r.filename });
    const info = el("p", { class: "muted" }, `№ ${r.device_id}${r.person ? `, ${r.person}` : ""}, ${fmtDate(r.mtime)}, ${fmtSize(r.size)}`);
    const buttons = [{ label: "Закрыть", kind: "ghost" }];
    if (ctx.can("download")) buttons.unshift({ label: "Скачать", action: () => { location.href = api.fileUrl(r.key, id, true); return false; } });
    modal(r.filename, el("div", { class: "viewer" }, media, info, r.comment && el("p", {}, `«${r.comment}»`)), buttons, true)
      .then(() => { if (media.pause) media.pause(); media.removeAttribute("src"); });
  }

  search();
  return () => selbar.remove();
}

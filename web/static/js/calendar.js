// Свой календарь вместо системного: системный не умеет показать под днём
// число записей архива. Значение хранится как ГГГГ-ММ-ДД, как у input[type=date].
import { el } from "./ui.js";

const MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август",
  "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const iso = (y, m, d) => `${y}-${String(m + 1).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
const shown = (v) => (v ? v.split("-").reverse().join(".") : "");
const todayIso = () => { const t = new Date(); return iso(t.getFullYear(), t.getMonth(), t.getDate()); };

// loadCounts(from, to) -> Promise<{"ГГГГ-ММ-ДД": число}>
export function datePicker(value, loadCounts) {
  let current = value;
  let pop = null;
  let drawn = 0;
  const input = el("input", { type: "text", readOnly: true, class: "date", placeholder: "дд.мм.гггг", value: shown(value) });

  function set(v) {
    current = v;
    input.value = shown(v);
    close();
  }

  function close() {
    if (!pop) return;
    pop.remove();
    pop = null;
    removeEventListener("pointerdown", outside, true);
    removeEventListener("resize", close);
    removeEventListener("scroll", close, true);
  }

  function outside(e) {
    if (!pop.contains(e.target) && e.target !== input) close();
  }

  function open() {
    const base = current ? new Date(`${current}T00:00`) : new Date();
    pop = el("div", { class: "cal" });
    document.body.append(pop);
    const r = input.getBoundingClientRect();
    pop.style.top = `${r.bottom + 6}px`;
    pop.style.left = `${Math.max(8, Math.min(r.left, innerWidth - pop.offsetWidth - 8))}px`;
    draw(base.getFullYear(), base.getMonth());
    addEventListener("pointerdown", outside, true);
    addEventListener("resize", close);
    addEventListener("scroll", close, true);
  }

  async function draw(y, m) {
    const token = ++drawn;
    const last = new Date(y, m + 1, 0).getDate();
    const shift = (new Date(y, m, 1).getDay() + 6) % 7;
    const days = [];
    for (let d = 1; d <= last; d++) {
      const day = iso(y, m, d);
      days.push(el("button", {
        type: "button", "data-day": day, onclick: () => set(day),
        class: [day === current && "sel", day === todayIso() && "today"].filter(Boolean).join(" "),
      }, el("b", {}, String(d)), el("small", {}, "")));
    }
    const go = (delta) => { const t = new Date(y, m + delta, 1); draw(t.getFullYear(), t.getMonth()); };
    pop.replaceChildren(
      el("div", { class: "cal-head" },
        el("button", { type: "button", class: "nav", title: "Предыдущий месяц", onclick: () => go(-1) }, "‹"),
        el("b", {}, `${MONTHS[m]} ${y}`),
        el("button", { type: "button", class: "nav", title: "Следующий месяц", onclick: () => go(1) }, "›")),
      el("div", { class: "cal-grid" },
        ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"].map((w) => el("span", { class: "wd" }, w)),
        Array.from({ length: shift }, () => el("span")), days),
      el("div", { class: "cal-foot" },
        el("button", { type: "button", class: "link", onclick: () => set("") }, "Очистить"),
        el("button", { type: "button", class: "link", onclick: () => set(todayIso()) }, "Сегодня")));
    let counts = {};
    try { counts = await loadCounts(iso(y, m, 1), iso(y, m, last)); } catch { return; }
    if (token !== drawn || !pop) return;
    for (const b of days) {
      const n = counts[b.dataset.day];
      if (!n) continue;
      b.classList.add("has");
      b.lastChild.textContent = n > 999 ? "999+" : String(n);
      b.title = `Записей: ${n}`;
    }
  }

  input.addEventListener("click", () => (pop ? close() : open()));
  input.addEventListener("keydown", (e) => {
    if (e.key === "Escape") close();
    else if (e.key === "Enter" || e.key === " " || e.key === "ArrowDown") { e.preventDefault(); if (!pop) open(); }
  });
  return { input, get value() { return current; } };
}

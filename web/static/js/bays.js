// Гнёзда: опрос раз в секунду, ячейки обновляются на месте, чтобы шли переходы.
import * as api from "./api.js";
import { el, fmtSize, page } from "./ui.js";

const TEXT = {
  identifying: "Определение номера", scanning: "Сканирование", copying: "Копирование",
  done: "Готово", error: "Ошибка", detached: "Переподключение", stopped: "Остановлено",
};

function makeBay(no) {
  const refs = {
    id: el("span", { class: "id" }, "Свободно"),
    person: el("span", { class: "person" }),
    fill: el("div", { class: "fill" }),
    msg: el("div", { class: "msg" }, "Вставьте регистратор"),
    dev: el("span", { class: "dev" }),
  };
  refs.root = el("div", { class: "bay idle" },
    el("div", { class: "no" }, "Гнездо", el("b", {}, String(no)), refs.dev),
    el("div", { class: "face" }, refs.fill, refs.id, refs.person),
    el("div", { class: "led" }), refs.msg);
  return refs;
}

function paint(refs, bay) {
  const state = bay ? bay.state : "idle";
  refs.root.className = `bay ${state}${refs.root.classList.contains("lit") ? " lit" : ""}`;
  refs.id.textContent = bay ? `№ ${bay.label}` : "Свободно";
  refs.person.textContent = bay ? bay.person : "";
  refs.dev.textContent = bay ? bay.devname : "";
  refs.fill.style.height = state === "copying" ? `${bay.percent}%` : "";
  refs.msg.textContent = !bay ? "Вставьте регистратор"
    : state === "copying" ? `Копирование ${bay.percent}%`
    : bay.message || TEXT[state] || state;
  refs.msg.title = refs.msg.textContent;
}

export function mount(view) {
  const free = el("b", {}, "—");
  const used = el("div", { class: "muted" });
  const fill = el("i");
  const bar = el("div", { class: "bar" }, fill);
  const grid = el("div", { class: "grid" });
  const overflow = el("p", { class: "muted", hidden: true });
  const wide = page(
    el("div", { class: "disk" }, el("div", {}, el("small", {}, "Диск архива"), free), bar, used),
    overflow, grid);
  wide.classList.add("wide");
  view.append(wide);
  const cells = [];

  // Ровные ряды, как на станции: 10 гнёзд — два ряда по 5, а не 6 + 4.
  function layout() {
    const min = innerWidth <= 720 ? 150 : 220;
    const fit = Math.max(1, Math.floor((grid.clientWidth + 14) / (min + 14)));
    const cols = Math.ceil(cells.length / Math.ceil(cells.length / fit)) || 1;
    grid.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
  }
  const resize = new ResizeObserver(layout);
  resize.observe(grid);
  let timer = null;
  let stopped = false;

  async function tick() {
    try {
      const data = await api.get("/api/bays");
      document.getElementById("live").classList.remove("off");
      if (data.disk) {
        const share = 1 - data.disk.free / data.disk.total;
        free.textContent = `${fmtSize(data.disk.free)} свободно`;
        used.textContent = `занято ${fmtSize(data.disk.total - data.disk.free)} из ${fmtSize(data.disk.total)}`;
        fill.style.width = `${Math.round(share * 100)}%`;
        bar.classList.toggle("full", share > 0.9);
      } else {
        free.textContent = "Диск не подключён";
        used.textContent = "";
        fill.style.width = "0";
      }
      while (cells.length < data.count) {
        const refs = makeBay(cells.length + 1);
        grid.append(refs.root);
        setTimeout(() => refs.root.classList.add("lit"), 120 + cells.length * 80);
        cells.push(refs);
        layout();
      }
      const byNo = new Map(data.bays.map((b) => [b.no, b]));
      cells.forEach((refs, i) => paint(refs, byNo.get(i + 1)));
    } catch (err) {
      document.getElementById("live").classList.add("off");
      if (err.status === 401) stopped = true;
    }
    if (!stopped) timer = setTimeout(tick, 1000);
  }
  tick();
  return () => { stopped = true; clearTimeout(timer); resize.disconnect(); };
}

// Настройки станции и панели. Диск архива меняется только на самой станции.
import * as api from "./api.js";
import { el, page, field, guard, toast, confirmDialog } from "./ui.js";

export function mount(view) {
  const box = el("div", { class: "settings" });
  view.append(page(box));

  async function load() {
    const s = await guard(api.get("/api/settings"));
    if (!s) return;
    const i = {
      web_enabled: el("input", { type: "checkbox", checked: s.web_enabled }),
      web_port: el("input", { type: "number", min: 1, max: 65535, value: s.web_port }),
      web_cert: el("input", { value: s.web_cert, placeholder: "Самоподписанный сертификат станции" }),
      web_key: el("input", { value: s.web_key, placeholder: "Ключ самоподписанного сертификата" }),
      web_external: el("input", { value: s.web_external, placeholder: "Например, 203.0.113.5 или cam.example.ru" }),
      bay_count: el("input", { type: "number", min: 1, max: 12, value: s.bay_count }),
      lock_timeout_minutes: el("input", { type: "number", min: 0, max: 1440, value: s.lock_timeout_minutes }),
      auto_cleanup_enabled: el("input", { type: "checkbox", checked: s.auto_cleanup_enabled }),
      auto_cleanup_days: el("input", { type: "number", min: 1, max: 3650, value: s.auto_cleanup_days }),
      cyclic_enabled: el("input", { type: "checkbox", checked: s.cyclic_enabled }),
    };
    const read = (key) => i[key].type === "checkbox" ? i[key].checked : i[key].type === "number" ? Number(i[key].value)
      : key === "web_external" ? i[key].value.trim().replace(/^https?:\/\//, "").replace(/\/+$/, "") : i[key].value.trim();

    async function save() {
      const changes = {};
      for (const key of Object.keys(i)) if (read(key) !== s[key]) changes[key] = read(key);
      if (!Object.keys(changes).length) { toast("Изменений нет"); return; }
      if (changes.web_enabled === false && !await confirmDialog("Выключить веб-панель?",
        "Панель перестанет открываться. Включить её снова можно только на станции.", "Выключить", true)) return;
      const res = await guard(api.post("/api/settings", { changes }));
      if (!res) return;
      toast("Настройки сохранены");
      if (res.restart && changes.web_port) {
        toast(`Панель переезжает на порт ${changes.web_port}`);
        setTimeout(() => { location.port = changes.web_port === 443 ? "" : String(changes.web_port); }, 2000);
      } else if (res.restart) {
        toast("Панель перезапускается, страница обновится");
        setTimeout(() => location.reload(), 2500);
      } else load();
    }

    box.replaceChildren(
      el("div", { class: "card" }, el("h2", {}, "Веб-панель"),
        field("Внешний адрес: белый IP или имя, по которому панель открывают из интернета", i.web_external),
        el("p", {}, "Адреса панели: ", ...(s.addresses.length ? s.addresses.flatMap((a, n) => [n ? ", " : "", el("b", {}, a)]) : ["не определены"])),
        el("p", { class: "muted" }, "Для входа из интернета на роутере пробросьте на станцию порт панели и порт 80 (перенаправление на HTTPS)."),
        el("div", { class: "row" }, el("label", { class: "check" }, i.web_enabled, "Панель включена"), field("Порт (443 — стандартный HTTPS)", i.web_port)),
        el("div", { class: "row" }, field("Свой сертификат (путь на станции)", i.web_cert), field("Ключ сертификата", i.web_key)),
        el("p", { class: "muted" }, "Оставьте пустыми, чтобы работать на сертификате станции: браузер один раз предупредит о нём.")),
      el("div", { class: "card" }, el("h2", {}, "Станция"),
        el("div", { class: "row" }, field("Количество гнёзд", i.bay_count), field("Блокировка вкладок станции, минут простоя", i.lock_timeout_minutes)),
        el("div", { class: "row" }, el("label", { class: "check" }, i.auto_cleanup_enabled, "Удалять видео старше"), field("Дней", i.auto_cleanup_days)),
        el("label", { class: "check" }, i.cyclic_enabled, "Циклическая запись: при нехватке места стирать самые старые видео"),
        el("p", { class: "muted" }, `Диск архива: ${s.backup_dest || "не выбран"}. Меняется только на станции. Версия: ${s.version || "неизвестна"}.`)),
      el("div", { class: "row" }, el("span", { class: "sp" }), el("button", { class: "btn", type: "button", onclick: save }, "Сохранить настройки")));
  }
  load();
}

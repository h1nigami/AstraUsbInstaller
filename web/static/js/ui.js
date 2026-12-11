// Мелкие помощники интерфейса. Данные вставляются только как текст.
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function toast(text, kind = "ok") {
  const box = el("div", { class: `toast ${kind}`, role: kind === "error" ? "alert" : "status" }, text);
  document.getElementById("toasts").append(box);
  setTimeout(() => { box.classList.add("out"); setTimeout(() => box.remove(), 350); }, kind === "error" ? 5000 : 2800);
}

export function modal(title, body, buttons = [], wide = false) {
  return new Promise((resolve) => {
    const close = (value) => { back.remove(); document.removeEventListener("keydown", onKey); resolve(value); };
    const onKey = (e) => { if (e.key === "Escape") close(null); };
    const box = el("div", { class: `modal${wide ? " wide" : ""}`, role: "dialog", "aria-modal": "true" },
      el("h3", {}, title), body,
      el("div", { class: "buttons" }, buttons.map((b) =>
        el("button", { class: `btn ${b.kind || ""}`, type: "button", onclick: async () => {
          if (!b.action) return close(b.value ?? null);
          try { const result = await b.action(); if (result !== false) close(result ?? true); }
          catch (err) { toast(err.message, "error"); }
        } }, b.label))));
    const back = el("div", { class: "backdrop", onclick: (e) => { if (e.target === back) close(null); } }, box);
    document.getElementById("layer").append(back);
    document.addEventListener("keydown", onKey);
    (box.querySelector("input, select, textarea") || box.querySelector(".btn"))?.focus();
  });
}

export const confirmDialog = (title, text, label, danger) =>
  modal(title, el("p", {}, text), [
    { label: "Отмена", kind: "ghost", value: false },
    { label, kind: danger ? "danger" : "", value: true }]);

export function fmtSize(bytes) {
  const units = ["Б", "КБ", "МБ", "ГБ", "ТБ"];
  let i = 0;
  while (bytes >= 1024 && i < units.length - 1) { bytes /= 1024; i++; }
  return `${bytes.toFixed(i && bytes < 10 ? 1 : 0).replace(".", ",")} ${units[i]}`;
}

export function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

export function field(label, input) {
  return el("label", {}, label, input);
}

export function page(...children) {
  return el("section", { class: "page" }, ...children);
}

export async function guard(promise, okText) {
  try {
    const result = await promise;
    if (okText) toast(okText);
    return result;
  } catch (err) {
    toast(err.message, "error");
    return undefined;
  }
}

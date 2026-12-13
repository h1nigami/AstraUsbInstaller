import assert from "node:assert/strict";
import { test } from "node:test";
import { setImmediate as tick } from "node:timers/promises";
import * as archive from "../../web/static/js/archive.js";
import * as devices from "../../web/static/js/devices.js";

// Минимальное дерево для событий модулей, без зависимостей и отдельного браузера.
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.handlers = {};
    this.classList = { toggle() {}, add() {} };
    this.value = "";
  }
  setAttribute(key, value) { this[key] = value; }
  append(...items) {
    this.children.push(...items);
    if (this.tag === "select") {
      const selected = this.children.find(el => el.selected) || this.children[0];
      this.value = String(selected?.value || "");
    }
  }
  replaceChildren(...items) { this.children = items; }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  click() { if (!this.disabled) return this.handlers.click?.({ stopPropagation() {} }); }
  querySelector() { return null; }
  remove() {}
  findAll(matches) {
    return [...(matches(this) ? [this] : []),
      ...this.children.flatMap(c => c instanceof Element ? c.findAll(matches) : [])];
  }
  get text() { return this.children.map(c => c.text ?? c.data).join(""); }
  button(label) { return this.findAll(el => el.tag === "button" && el.text === label)[0]; }
  first(tag) { return this.findAll(el => el.tag === tag)[0]; }
}

const id = "9007199254740993";
const response = (data, status = 200) => ({
  ok: status === 200, status, headers: { get: () => "application/json" }, json: async () => data,
});

async function mount(t, module, submit, device = {}) {
  const view = new Element("main"), layer = new Element("div"), toasts = new Element("div");
  globalThis.Node = Element;
  globalThis.document = {
    createElement: tag => new Element(tag), createTextNode: data => ({ data }),
    getElementById: name => name === "layer" ? layer : toasts,
    addEventListener() {}, removeEventListener() {},
  };
  t.mock.method(globalThis, "setTimeout", () => 0);
  t.mock.method(globalThis, "fetch", async (path, init) => {
    if (init.method === "POST") return submit(path, JSON.parse(init.body));
    if (path.startsWith("/api/search")) return response({
      files: ["a", "b"].map(key => ({ key, filename: key + ".mp4", size: 10, device_id: id })),
    });
    return response({ devices: [{ id, name: "Имя", person: "Петров", employee_id: null, ...device }],
      staff: [{ id: 7, full_name: "Сидоров", department: "Смена" }], departments: [] });
  });
  module.mount(view, { can: () => true });
  await tick();
  return { view, layer, toasts, rows: () => view.findAll(el => el.className?.startsWith("rec")) };
}

test("ответ «не стирать» обновляет исходное выделение", async t => {
  let finish, sent;
  const { view, rows } = await mount(t, archive, (path, data) => {
    sent = data;
    return new Promise(resolve => { finish = () => resolve(response({})); });
  });
  rows()[0].click();
  const pending = view.button("Не стирать").click();
  assert.deepEqual(sent, { keys: ["a"], keep: true });
  rows()[0].click();
  rows()[1].click();
  finish();
  await pending;
  assert.match(rows()[0].text, /не стирать/);
  assert.doesNotMatch(rows()[1].text, /не стирать/);
});

test("комментарий сохраняется на файле из открытой карточки", async t => {
  let sent;
  const { view, layer, rows } = await mount(t, archive, (path, data) => { sent = data; return response({}); });
  rows()[0].click();
  const pending = view.button("Комментарий").click();
  layer.first("textarea").value = "Наблюдение";
  rows()[0].click();
  rows()[1].click();
  await layer.button("Сохранить").click();
  await pending;
  assert.deepEqual(sent.keys, ["a"]);
  assert.match(rows()[0].text, /Наблюдение/);
  assert.doesNotMatch(rows()[1].text, /Наблюдение/);
});

test("подтверждение удаления привязано к показанному выбору", async t => {
  let sent;
  const { view, layer, rows } = await mount(t, archive, (path, data) => { sent = data; return response({ deleted: 1 }); });
  rows()[0].click();
  const pending = view.button("Стереть").click();
  rows()[0].click();
  rows()[1].click();
  layer.button("Стереть").click();
  await pending;
  assert.deepEqual(sent.keys, ["a"]);
});

test("переименование не очищает введённое на станции ФИО", async t => {
  const requests = [];
  const { view } = await mount(t, devices, (path, data) => { requests.push([path, data]); return response({}); });
  view.first("input").value = "Второй";
  await view.button("Сохранить").click();
  assert.deepEqual(requests, [["/api/devices/rename", { id, name: "Второй" }]]);
  assert.match(view.first("select").text, /Петров/);
  await view.button("Сохранить").click();
  assert.equal(requests.length, 1);
});

test("явное снятие назначения не меняет имя", async t => {
  const requests = [];
  const { view } = await mount(t, devices, (path, data) => { requests.push([path, data]); return response({}); });
  view.first("select").value = "";
  await view.button("Сохранить").click();
  assert.deepEqual(requests, [["/api/devices/assign", { id, employee_id: null }]]);
});

test("ошибка переименования прерывает сохранение", async t => {
  const requests = [];
  const { view, toasts } = await mount(t, devices, path => {
    requests.push(path);
    return response({ error: "Ошибка записи" }, 400);
  });
  view.first("input").value = "Второй";
  view.first("select").value = "7";
  await view.button("Сохранить").click();
  assert.deepEqual(requests, ["/api/devices/rename"]);
  assert.match(toasts.text, /Ошибка записи/);
  assert.doesNotMatch(toasts.text, /Сохранено/);
});

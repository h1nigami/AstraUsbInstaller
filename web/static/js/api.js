// Запросы к станции. Изменения — только POST с JSON и X-Requested-With (защита от CSRF).
let unauthorized = () => {};
export const onUnauthorized = (fn) => { unauthorized = fn; };

export class ApiError extends Error {
  constructor(message, status) { super(message); this.status = status; }
}

async function call(method, path, body, asBlob) {
  const headers = { "X-Requested-With": "fetch" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let resp;
  try {
    resp = await fetch(path, { method, headers, credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body) });
  } catch {
    throw new ApiError("Нет связи со станцией", 0);
  }
  if (resp.status === 401 && path !== "/api/login") {
    unauthorized();
    throw new ApiError("Войдите заново", 401);
  }
  if (resp.ok && asBlob) {
    try { return await resp.blob(); }
    catch { throw new ApiError("Скачивание прервано. Обновите список файлов и повторите попытку.", 0); }
  }
  const isJson = (resp.headers.get("content-type") || "").includes("json");
  const data = isJson ? await resp.json() : null;
  if (!resp.ok) throw new ApiError((data && data.error) || `Ошибка ${resp.status}`, resp.status);
  return data;
}

export const get = (path, params) => {
  const query = params ? "?" + new URLSearchParams(Object.entries(params).filter(([, v]) => v !== "" && v != null)) : "";
  return call("GET", path + query);
};
export const post = (path, body = {}) => call("POST", path, body);
// ponytail: zip целиком собирается в памяти браузера; для архивов в десятки ГБ нужен GET с токеном.
export const postBlob = (path, body) => call("POST", path, body, true);
export const fileUrl = (key, archive_id, download) =>
  `/api/file?${new URLSearchParams({ key, archive_id, ...(download ? { download: "1" } : {}) })}`;

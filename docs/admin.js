"use strict";

const get = (id) => document.getElementById(id);
const login = get("login");
const setup = document.querySelector(".setup");
const dashboard = get("dashboard");
const numberFormat = new Intl.NumberFormat("ru");
const dateFormat = new Intl.DateTimeFormat("ru", {dateStyle: "medium", timeStyle: "short"});
let session;

function feedback(message, isError = false) {
  const panel = get("feedback");
  panel.textContent = message;
  panel.dataset.state = isError ? "error" : "success";
  panel.hidden = !message;
}

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch((session?.endpoint || location.origin) + path, {
      method,
      body,
      headers: session ? {Authorization: "Bearer " + session.key} : {},
      redirect: "error",
      credentials: session ? "omit" : "same-origin",
      signal: AbortSignal.timeout(35000),
    });
  } catch {
    throw new Error("Проверьте адрес Cloudflare Worker и убедитесь, что он опубликован.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(data.error || "Сервер вернул ошибку. Обновите страницу и попробуйте снова.");
  }
  return data;
}

async function refresh() {
  const status = await api("/admin/status");
  const connectionStatus = {
    connected: "Webhook подключён",
    unconfigured: "Ожидает подключения",
    unavailable: "Telegram не подтвердил статус",
    other: "Telegram подключён к другому адресу",
  };
  get("connection").textContent = status.tokenConfigured
    ? connectionStatus[status.webhook]
    : "Добавьте секрет TELEGRAM_BOT_TOKEN в Cloudflare.";
  get("connect").hidden = !status.tokenConfigured || status.webhook !== "unconfigured";
  const lastUpdate = status.lastUpdate
    ? "Последнее событие — " + dateFormat.format(new Date(status.lastUpdate * 1000))
    : "Первое событие ещё не получено.";
  get("last-update").textContent = status.pendingUpdates ? lastUpdate + " · Telegram ожидает " + status.pendingUpdates : lastUpdate;
  const link = get("bot-link");
  link.hidden = !status.username;
  if (status.username) {
    link.href = "https://t.me/" + encodeURIComponent(status.username);
    link.textContent = "@" + status.username;
  }
  for (const metric of ["users", "connections", "pings", "queued"]) {
    get(metric).textContent = numberFormat.format(status[metric]);
  }
  for (const response of ["pending", "details", "accepted", "declined"]) {
    get(response).textContent = numberFormat.format(status.responses[response] || 0);
  }
  setup.hidden = true;
  dashboard.hidden = false;
  if (!session) document.dispatchEvent(new Event("pluribus:admin-open"));
}

async function act(button, operation) {
  button.disabled = true;
  feedback("");
  try {
    await operation();
  } catch (error) {
    feedback(error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function loadPanel() {
  if (location.hostname.endsWith(".github.io")) {
    get("worker-entry").hidden = false;
    return;
  }
  const state = await api("/admin/login");
  if (state.authenticated) {
    await refresh();
  } else if (state.enabled) {
    get("telegram-entry").hidden = false;
    get("telegram-login").disabled = !state.ready;
    if (!state.ready) feedback("Подключите бота и проверьте TELEGRAM_BOT_TOKEN в Cloudflare.", true);
  } else {
    get("endpoint").value = location.origin;
    login.hidden = false;
  }
}

get("telegram-login").addEventListener("click", () => act(get("telegram-login"), async () => {
  const confirmation = get("login-confirmation");
  confirmation.hidden = true;
  const challenge = await api("/admin/login/start", "POST");
  get("login-code").textContent = challenge.code;
  get("login-link").href = challenge.url;
  confirmation.hidden = false;
  try {
    const deadline = Date.now() + challenge.expiresIn * 1000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 2000));
      const result = await api("/admin/login/finish", "POST");
      if (result.state === "authenticated") {
        await refresh();
        return;
      }
      if (result.state !== "pending") break;
    }
    throw new Error("Запрос на вход истёк. Начните вход заново.");
  } finally {
    confirmation.hidden = true;
  }
}));

login.addEventListener("submit", (event) => {
  event.preventDefault();
  act(get("open"), async () => {
    const url = new URL(get("endpoint").value.trim());
    const key = get("key").value.trim();
    if (url.protocol !== "https:" || !url.hostname.endsWith(".workers.dev") ||
        url.username || url.password || url.port || url.pathname !== "/" || url.search || url.hash) {
      throw new Error("Укажите HTTPS-адрес Worker на workers.dev.");
    }
    if (!/^[A-Za-z0-9_-]{32,128}$/.test(key)) {
      throw new Error("Ключ должен содержать от 32 до 128 латинских букв, цифр, дефисов или подчёркиваний.");
    }
    session = {endpoint: url.origin, key};
    try {
      await refresh();
    } catch (error) {
      session = undefined;
      throw error;
    }
    get("key").value = "";
    get("generated").hidden = true;
    get("generated").textContent = "";
  });
});

get("generate").addEventListener("click", async () => {
  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const key = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  get("key").value = key;
  const generated = get("generated");
  try {
    await navigator.clipboard.writeText(key);
    generated.textContent = "Ключ скопирован. Добавьте его в Cloudflare как секрет PLURIBUS_ADMIN_KEY.";
  } catch {
    generated.textContent = "Ключ для секрета PLURIBUS_ADMIN_KEY: " + key;
  }
  generated.hidden = false;
});

get("refresh").addEventListener("click", () => act(get("refresh"), refresh));
get("connect").addEventListener("click", () => act(get("connect"), async () => {
  await api("/admin/connect", "POST");
  await refresh();
  feedback("Telegram успешно подключён.");
}));
get("logout").addEventListener("click", () => act(get("logout"), async () => {
  if (!session) await api("/admin/logout", "POST");
  session = undefined;
  document.dispatchEvent(new Event("pluribus:admin-close"));
  dashboard.hidden = true;
  setup.hidden = false;
  (login.hidden ? get("telegram-login") : get("key")).focus();
}));

loadPanel().catch((error) => feedback(error.message, true));

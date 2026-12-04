const $ = id => document.getElementById(id);
const login = $("login");
const filters = $("filters");
const chart = $("chart");
const ctx = chart.getContext("2d");
const date = new Intl.DateTimeFormat("es-CO", { dateStyle: "medium", timeStyle: "short" });
const axisDate = new Intl.DateTimeFormat("es-CO", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
const number = new Intl.NumberFormat("es-CO", { maximumFractionDigits: 2 });
const contexts = { fasting: "En ayunas", before_meal: "Antes de comer", after_meal: "Después de comer", other: "Otro" };

let accessToken;
let refreshRequest;
let pending;
let series;
let selection = -1;
let coordinates = [];

class ApiError extends Error {
  constructor(status) {
    super("La solicitud falló");
    this.status = status;
  }
}

async function request(path, options = {}) {
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store", ...options });
  if (!response.ok) throw new ApiError(response.status);
  return response;
}

function withSessionLock(operation) {
  return navigator.locks ? navigator.locks.request("glucovida-session", operation) : operation();
}

async function authPost(action, body, bearer) {
  const csrf = await (await request("/api/v1/auth/csrf")).json();
  const headers = { "X-CSRF-Token": csrf.csrf_token };
  if (bearer) headers.Authorization = "Bearer " + bearer;
  if (body) headers["Content-Type"] = "application/json";
  return request("/api/v1/auth/" + action, {
    method: "POST", headers, body: body ? JSON.stringify(body) : undefined,
  });
}

async function refreshAccess() {
  if (!refreshRequest) {
    refreshRequest = withSessionLock(async () => {
      const response = await authPost("refresh");
      accessToken = (await response.json()).access_token;
    }).finally(() => { refreshRequest = undefined; });
  }
  return refreshRequest;
}

async function loadPage(query, signal) {
  const token = accessToken;
  const fetchPage = () => request("/api/v1/glucose/evolution?" + query, {
    headers: { Authorization: "Bearer " + accessToken }, signal,
  });
  try {
    return await (await fetchPage()).json();
  } catch (error) {
    if (error.status !== 401 || signal.aborted) throw error;
    if (token === accessToken) await refreshAccess();
    return (await fetchPage()).json();
  }
}

function showDashboard(active) {
  $("signin").hidden = active;
  $("dashboard").hidden = !active;
  $("logout").hidden = !active;
  if (!active) {
    pending?.abort();
    accessToken = undefined;
    series = undefined;
    $("points").replaceChildren();
    $("period-label").textContent = "";
    $("chart-area").hidden = true;
    ctx.clearRect(0, 0, chart.width, chart.height);
  }
}

function customQuery(values) {
  const from = values.get("from");
  const to = values.get("to");
  if (!from || !to || from > to) throw new Error("Selecciona un intervalo válido.");
  return {
    from_at: new Date(from + "T00:00:00").toISOString(),
    to_at: new Date(to + "T23:59:59.999").toISOString().replace(/Z$/, "999Z"),
  };
}

async function loadEvolution() {
  pending?.abort();
  const controller = new AbortController();
  pending = controller;
  series = undefined;
  selection = -1;
  $("chart-area").hidden = true;
  $("period-label").textContent = "";
  $("chart-status").textContent = "Cargando mediciones…";
  const values = new FormData(filters);
  const params = new URLSearchParams({ unit: values.get("unit"), limit: "500" });
  if (values.get("context")) params.set("context", values.get("context"));
  try {
    if (values.get("period") === "custom") {
      for (const [key, value] of Object.entries(customQuery(values))) params.set(key, value);
    } else {
      params.set("days", values.get("period"));
    }

    const first = await loadPage(params, controller.signal);
    const points = [...first.points];
    params.delete("days");
    params.set("from_at", first.from_at);
    params.set("to_at", first.to_at);
    let offset = first.next_offset;
    while (offset !== null) {
      params.set("offset", String(offset));
      $("chart-status").textContent = "Cargando " + number.format(points.length) + " mediciones…";
      const page = await loadPage(params, controller.signal);
      points.push(...page.points);
      offset = page.next_offset;
    }
    if (controller.signal.aborted) return;

    $("period-label").textContent = date.format(new Date(first.from_at)) + " – " + date.format(new Date(first.to_at));
    if (!points.length) {
      $("chart-status").textContent = "No hay mediciones para este período y contexto.";
      return;
    }
    series = { ...first, points };
    $("chart-status").textContent = "";
    $("chart-area").hidden = false;
    renderRows();
    draw();
  } catch (error) {
    if (controller.signal.aborted) return;
    if (error.status === 401) {
      showDashboard(false);
      $("login-status").textContent = "Tu sesión terminó. Inicia sesión de nuevo.";
      return;
    }
    $("chart-status").textContent = error.status === 403
      ? "Se requiere autorización vigente para consultar datos de salud."
      : error instanceof ApiError ? "No se pudieron cargar las mediciones. Vuelve a intentarlo." : error.message;
  }
}

function renderRows() {
  const rows = document.createDocumentFragment();
  for (const point of series.points) {
    const row = document.createElement("tr");
    for (const text of [
      date.format(new Date(point.measured_at)), number.format(Number(point.value)) + " " + series.unit,
      contexts[point.context] ?? "Sin contexto",
    ]) {
      const cell = row.insertCell();
      cell.textContent = text;
    }
    rows.append(row);
  }
  $("points").replaceChildren(rows);
}

function draw() {
  if (!series) return;

  const width = chart.clientWidth;
  const height = chart.clientHeight;
  const scale = window.devicePixelRatio || 1;
  chart.width = Math.round(width * scale);
  chart.height = Math.round(height * scale);
  ctx.scale(scale, scale);
  const x0 = 51, x1 = width - 18, y0 = 25, y1 = height - 46;
  if (x1 <= x0 || y1 <= y0) return;

  const start = Date.parse(series.from_at), end = Date.parse(series.to_at);
  let min = Infinity, max = -Infinity;
  for (const point of series.points) {
    min = Math.min(min, Number(point.value));
    max = Math.max(max, Number(point.value));
  }
  const pad = Math.max((max - min) * .18, series.unit === "mg/dL" ? 5 : .3);
  min -= pad;
  max += pad;

  ctx.font = "12px Segoe UI, sans-serif";
  ctx.fillStyle = "#4b6273";
  ctx.textAlign = "left";
  ctx.fillText(series.unit, x0, 13);
  for (let index = 0; index <= 4; index++) {
    const ratio = index / 4;
    const y = y1 - ratio * (y1 - y0);
    ctx.beginPath();
    ctx.strokeStyle = "#dbe5ec";
    ctx.moveTo(x0, y);
    ctx.lineTo(x1, y);
    ctx.stroke();
    ctx.textAlign = "right";
    ctx.fillText(number.format(min + ratio * (max - min)), x0 - 8, y + 4);
  }
  ctx.textAlign = "left";
  ctx.fillText(axisDate.format(new Date(start)), x0, y1 + 23);
  if (end > start && width >= 340) {
    ctx.textAlign = "right";
    ctx.fillText(axisDate.format(new Date(end)), x1, y1 + 23);
  }

  coordinates = series.points.map(point => ({
    x: end === start ? (x0 + x1) / 2 : x0 + (Date.parse(point.measured_at) - start) * (x1 - x0) / (end - start),
    y: y1 - (Number(point.value) - min) * (y1 - y0) / (max - min),
  }));
  ctx.strokeStyle = "#00776e";
  ctx.lineWidth = 2;
  ctx.beginPath();
  coordinates.forEach(({x, y}, index) => index ? ctx.lineTo(x, y) : ctx.moveTo(x, y));
  ctx.stroke();
  ctx.fillStyle = "#00665e";
  for (const {x, y} of coordinates) {
    ctx.beginPath();
    ctx.arc(x, y, 3, 0, Math.PI * 2);
    ctx.fill();
  }

  if (selection >= 0) {
    const point = series.points[selection];
    const location = coordinates[selection];
    const text = date.format(new Date(point.measured_at)) + " · " + number.format(Number(point.value)) + " " + series.unit;
    const boxWidth = ctx.measureText(text).width + 18;
    const x = Math.max(0, Math.min(location.x + 8, width - boxWidth));
    const y = Math.max(0, location.y - 28);
    ctx.fillStyle = "#16283b";
    ctx.fillRect(x, y, boxWidth, 24);
    ctx.textAlign = "left";
    ctx.fillStyle = "#fff";
    ctx.fillText(text, x + 9, y + 16);
  }
}

chart.addEventListener("pointermove", event => {
  if (!series) return;
  let closest = -1;
  let distance = 16;
  coordinates.forEach(({x, y}, index) => {
    const delta = Math.hypot(x - event.offsetX, y - event.offsetY);
    if (delta < distance) { closest = index; distance = delta; }
  });
  if (closest !== selection) { selection = closest; draw(); }
});
chart.addEventListener("pointerleave", () => { selection = -1; draw(); });
new ResizeObserver(draw).observe(chart);

$("period").addEventListener("change", () => {
  const custom = $("period").value === "custom";
  $("custom").hidden = !custom;
  for (const input of $("custom").querySelectorAll("input")) input.required = custom;
});
filters.addEventListener("submit", event => { event.preventDefault(); void loadEvolution(); });

login.addEventListener("submit", async event => {
  event.preventDefault();
  const submit = login.querySelector('button[type="submit"]');
  submit.disabled = true;
  $("login-status").textContent = "Iniciando sesión…";
  try {
    const body = Object.fromEntries(new FormData(login));
    const response = await withSessionLock(() => authPost("login", body));
    accessToken = (await response.json()).access_token;
    login.reset();
    $("login-status").textContent = "";
    showDashboard(true);
    await loadEvolution();
  } catch (error) {
    $("login-status").textContent = error.status === 401 ? "Correo o contraseña incorrectos."
      : error.status === 429 ? "Demasiados intentos. Espera antes de volver a intentar."
      : "No se pudo iniciar sesión. Vuelve a intentarlo.";
    login.elements.password.value = "";
  } finally {
    submit.disabled = false;
  }
});

$("logout").addEventListener("click", async () => {
  const button = $("logout");
  button.disabled = true;
  pending?.abort();
  try {
    await withSessionLock(() => authPost("logout", undefined, accessToken));
    showDashboard(false);
    $("login-status").textContent = "Sesión cerrada.";
  } catch {
    $("chart-status").textContent = "No se pudo cerrar la sesión. Vuelve a intentarlo.";
  } finally {
    button.disabled = false;
  }
});

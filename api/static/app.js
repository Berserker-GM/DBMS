// Dashboard: polls the JSON API every few seconds and renders four panels.
// All text from the server is inserted with textContent (never innerHTML),
// because reasons and rejection messages can contain user-supplied values.
"use strict";

const REFRESH_MS = (Number(document.body.dataset.refresh) || 5) * 1000;
const $ = (id) => document.getElementById(id);
const nameInput = $("ack-name");
nameInput.value = localStorage.getItem("ackName") || "";
nameInput.addEventListener("input", () => {
  localStorage.setItem("ackName", nameInput.value);
  nameInput.classList.remove("missing");
});

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const fmt = (value, digits = 1, unit = "") =>
  value === null || value === undefined ? "–" : `${Number(value).toFixed(digits)}${unit}`;
const time = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "never");
const bandClass = (band) => "band-" + String(band).replace(" ", "-");

let bannerTimer = null;
function banner(message, kind = "error") {
  const box = $("banner");
  clearTimeout(bannerTimer);
  if (!message) { box.hidden = true; return; }
  box.textContent = message;
  box.className = "banner" + (kind === "info" ? " info" : "");
  box.hidden = false;
  if (kind === "info") bannerTimer = setTimeout(() => { box.hidden = true; }, 5000);
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  } catch (err) {
    throw new Error("API not reachable. Is the server running? (.\\run.ps1 api)");
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    let detail = body.detail;
    if (Array.isArray(detail)) detail = detail.map((d) => d.msg.replace(/^Value error, /, "")).join("; ");
    const error = new Error(detail || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return body;
}

// ------------------------------------------------------------------ panels
function renderZones(zones) {
  const body = $("zones");
  body.replaceChildren(...zones.map((z) =>
    el("tr", {},
      el("td", {}, el("strong", {}, z.zone_name)),
      el("td", {}, z.vegetation_type, " ×", Number(z.risk_multiplier).toFixed(2)),
      el("td", { class: "num score" }, z.risk_score === null ? "–" : fmt(z.risk_score)),
      el("td", {}, el("span", { class: "chip " + bandClass(z.risk_band) }, z.risk_band)),
      el("td", {}, z.alert_severity
        ? el("span", { class: "chip sev-" + z.alert_severity, title: `alert #${z.alert_id}, ${z.alert_status}` },
            z.alert_severity + (z.alert_status === "acknowledged" ? " ✓" : ""))
        : el("span", { class: "chip sev-none" }, "none")),
      el("td", { class: "num" }, fmt(z.avg_temperature_c, 1, " °C")),
      el("td", { class: "num" }, fmt(z.avg_humidity_pct, 1, " %")),
      el("td", { class: "num" }, fmt(z.avg_wind_kmh, 1, " km/h")),
      el("td", { class: "num" }, fmt(z.avg_smoke_ppm, 1, " ppm")),
      el("td", { class: "num" }, `${z.reading_count} / ${z.active_node_count}`),
    )));
}

function renderAlerts(alerts) {
  $("alert-count").textContent = alerts.length;
  $("alert-count").classList.toggle("hot", alerts.length > 0);
  const box = $("alerts");
  if (alerts.length === 0) {
    box.replaceChildren(el("p", { class: "empty" }, "No open or acknowledged alerts."));
    return;
  }
  box.replaceChildren(...alerts.map((a) => {
    const acked = a.status === "acknowledged";
    return el("div", { class: "alert" },
      el("span", { class: "chip sev-" + a.severity }, a.severity),
      el("div", {},
        el("div", { class: "title" }, `#${a.alert_id} ${a.zone_name}`),
        el("div", { class: "meta" },
          `${a.status} · open ${a.open_minutes} min · triggered by ${a.trigger_node_code} ` +
          `(${Number(a.trigger_latitude).toFixed(4)}, ${Number(a.trigger_longitude).toFixed(4)})` +
          (a.escalated_at ? ` · escalated ${time(a.escalated_at)}` : ""))),
      el("div", { class: "actions" },
        acked ? el("span", { class: "acked" }, `✓ acknowledged by ${a.acknowledged_by}`)
              : el("button", { onclick: () => acknowledge(a.alert_id) }, "Acknowledge"),
        el("button", { class: "secondary", onclick: () => resolve(a.alert_id) }, "Resolve")),
      el("div", { class: "reason" }, a.reason));
  }));
}

function renderNodes(nodes) {
  $("node-count").textContent = nodes.length;
  $("node-count").classList.toggle("hot", nodes.some((n) => n.is_silent));
  const list = $("nodes");
  if (nodes.length === 0) {
    list.replaceChildren(el("li", { class: "empty" }, "All active nodes are reporting."));
    return;
  }
  list.replaceChildren(...nodes.map((n) =>
    el("li", {},
      el("span", { class: "tag " + (n.is_silent ? "silent" : "planned") }, n.is_silent ? "SILENT" : n.node_status.toUpperCase()),
      el("strong", {}, n.node_code), ` ${n.zone_name} · `,
      n.last_reading_at ? `last reading ${time(n.last_reading_at)}` : "never reported",
      ` · battery ${fmt(n.battery_pct, 0, " %")}`)));
}

function renderRejections(data) {
  $("reject-count").textContent = data.count;
  $("reject-count").classList.toggle("hot", data.count > 0);
  const list = $("rejections");
  if (data.items.length === 0) {
    list.replaceChildren(el("li", { class: "empty" }, "No rejected readings in the last hour."));
    return;
  }
  const more = data.count > data.items.length ? [el("li", { class: "empty" }, `…and ${data.count - data.items.length} older`)] : [];
  list.replaceChildren(...data.items.map((r) =>
    el("li", {}, el("span", { class: "when" }, time(r.rejected_at)), r.error_message)), ...more);
}

// ----------------------------------------------------------------- actions
async function acknowledge(id) {
  const name = nameInput.value.trim();
  if (!name) {
    nameInput.classList.add("missing");
    nameInput.focus();
    banner("Type your name in “Acknowledge as” before acknowledging an alert.");
    return;
  }
  try {
    await api(`/alerts/${id}/acknowledge`, { method: "POST", body: JSON.stringify({ name }) });
    banner(`Alert #${id} acknowledged by ${name}.`, "info");
  } catch (err) {
    banner(`Could not acknowledge alert #${id}: ${err.message}`);
  }
  refresh();
}

async function resolve(id) {
  try {
    await api(`/alerts/${id}/resolve`, { method: "POST" });
    banner(`Alert #${id} resolved.`, "info");
  } catch (err) {
    banner(`Could not resolve alert #${id}: ${err.message}`);
  }
  refresh();
}

// ----------------------------------------------------------------- polling
const lastData = {};
// open_for / reading_age tick every second; the panels show minutes or times instead,
// so they are ignored when deciding whether anything visible changed.
const VOLATILE = new Set(["open_for", "reading_age"]);
function renderIfChanged(key, data, render) {
  const json = JSON.stringify(data, (k, v) => (VOLATILE.has(k) ? undefined : v));
  if (lastData[key] === json) return;
  lastData[key] = json;
  render(data);
}

let lastError = null;
async function refresh() {
  try {
    const [zones, alerts, nodes, rejections] = await Promise.all([
      api("/zones/risk"), api("/alerts"), api("/nodes/attention"), api("/rejections?minutes=60"),
    ]);
    // Redraw a panel only when its data changed, so buttons are not replaced
    // under the user's cursor every few seconds.
    renderIfChanged("zones", zones, renderZones);
    renderIfChanged("alerts", alerts, renderAlerts);
    renderIfChanged("nodes", nodes, renderNodes);
    renderIfChanged("rejections", rejections, renderRejections);
    $("updated").textContent = "Updated " + new Date().toLocaleTimeString();
    if (lastError) banner(null);
    lastError = null;
  } catch (err) {
    lastError = err;
    banner(err.message);
    $("updated").textContent = "Update failed " + new Date().toLocaleTimeString();
  }
}

refresh();
setInterval(refresh, REFRESH_MS);

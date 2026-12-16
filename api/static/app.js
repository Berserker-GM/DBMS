// Dashboard: renders the panels from the JSON API.
// Two ways data arrives:
//   1. Live push: EventSource("/events"). The API LISTENs on PostgreSQL's
//      'wildfire_changes' channel; every committed change (trigger log_change)
//      arrives here at once, is shown in the change feed, and triggers a refresh.
//   2. Polling every few seconds, as a fallback and for time-based states
//      (a node becomes "silent" because time passes, not because a row changed).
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

// ---------------------------------------------------------- change feed
const FEED_MAX = 30;
const feedRows = [];          // newest first
const seenIds = new Set();
let changeTotal = 0;

function addChanges(changes, live) {
  let added = 0;
  for (const c of changes) {
    if (seenIds.has(c.change_id)) continue;
    seenIds.add(c.change_id);
    feedRows.push({ ...c, fresh: live });
    added++;
  }
  feedRows.sort((a, b) => b.change_id - a.change_id);
  feedRows.splice(FEED_MAX);
  if (added) renderFeed();
}

function renderFeed() {
  const body = $("changes");
  if (feedRows.length === 0) {
    body.replaceChildren(el("tr", {}, el("td", { colspan: 6, class: "empty" },
      "No changes yet. Run the simulator, click a button, or change a row in psql.")));
    return;
  }
  body.replaceChildren(...feedRows.map((c) => {
    const row = el("tr", { class: c.fresh ? "fresh" : "" },
      el("td", { class: "when" }, time(c.changed_at)),
      el("td", {}, el("span", { class: "op op-" + c.operation.toLowerCase() }, c.operation)),
      el("td", {}, el("code", {}, c.table_name)),
      el("td", {}, c.row_key || "–"),
      el("td", { class: "what" }, c.summary),
      el("td", { class: "by" }, c.changed_by));
    c.fresh = false;           // highlight only once
    return row;
  }));
}

// Which panels show data from which table, so a change can light them up.
const TABLE_PANELS = {
  sensor_reading: ["zones"], alert_log: ["zones", "alerts"], sensor_node: ["nodes", "zones"],
  rejected_reading: ["rejections"], alert_rule: ["zones"], system_config: ["zones", "nodes"],
  forest_zone: ["zones"], weather_station: [],
};

function flash(id) {
  const node = $(id);
  if (!node) return;
  node.classList.remove("flash");
  void node.offsetWidth;       // restart the CSS animation
  node.classList.add("flash");
}

// --------------------------------------------------------------- live push
let live = false;
function setLive(on) {
  live = on;
  const badge = $("live");
  badge.className = "live " + (on ? "on" : "off");
  badge.textContent = on ? "● LIVE" : "○ reconnecting… (polling)";
}

async function loadHealth() {
  try {
    const h = await api("/health");
    $("conn-info").textContent = `${h.dbname} @ ${h.host}:${h.port} (v${h.postgres})`;
  } catch (err) {
    $("conn-info").textContent = "not reachable";
  }
}

function connectLive() {
  if (!window.EventSource) return;           // very old browser: polling only
  const source = new EventSource("/events");
  source.addEventListener("ready", () => {
    setLive(true);
    loadHealth();
    loadFeed();                              // catch up on anything missed while disconnected
    scheduleRefresh();
  });
  source.addEventListener("change", (event) => {
    const c = JSON.parse(event.data);
    changeTotal++;
    $("change-total").textContent = changeTotal;
    ["flow-db", "flow-trigger", "flow-api", "flow-page"].forEach((id, i) => setTimeout(() => flash(id), i * 120));
    (TABLE_PANELS[c.table] || []).forEach((p) => flash("panel-" + p));
    flash("panel-changes");
    addChanges([{ change_id: c.id, changed_at: c.at, table_name: c.table, operation: c.op,
                  row_key: c.key, summary: c.summary, changed_by: c.by }], true);
    scheduleRefresh();
  });
  source.onerror = () => setLive(false);     // EventSource reconnects by itself
}

async function loadFeed() {
  try {
    addChanges(await api(`/changes?limit=${FEED_MAX}`), false);
    if (feedRows.length === 0) renderFeed();
  } catch (err) { /* the banner from refresh() already explains */ }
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

// Many changes can arrive at once (a simulator tick inserts ~11 readings):
// collapse them into one refresh, and never run two refreshes at the same time.
let refreshTimer = null, refreshing = false, refreshAgain = false;
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(async () => {
    if (refreshing) { refreshAgain = true; return; }
    refreshing = true;
    await refresh();
    refreshing = false;
    if (refreshAgain) { refreshAgain = false; scheduleRefresh(); }
  }, 150);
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
loadHealth();
loadFeed();
connectLive();
setInterval(refresh, REFRESH_MS);

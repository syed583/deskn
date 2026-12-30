"use strict";
// Desk frontend. No secrets are kept here: the MT5 password is posted once to
// the local server and the field is cleared straight away.
const $ = (id) => document.getElementById(id);
const h = (tag, props = {}, ...kids) => {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids) el.append(kid);
  return el;
};
const api = async (method, url, body) => {
  const res = await fetch(url, {
    method, headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const d = data.detail;
    throw new Error(typeof d === "string" ? d : "Request failed. Check the values.");
  }
  return data;
};
const fmt = (n) => (n === null || n === undefined ? "–" : Number(n).toFixed(2));
let expiryCode = "DEC";
let state = null, lastLogId = 0, logs = [], logHideBelow = 0;
const cards = new Map();

// ---- tabs ---------------------------------------------------------------
document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
  for (const v of ["dashboard", "trades", "logs", "settings"])
    $("view-" + v).classList.toggle("hidden", v !== tab.dataset.view);
  if (tab.dataset.view === "settings") loadSettings();
  if (tab.dataset.view === "trades") loadTrades();
}));
document.querySelectorAll("[data-close]").forEach((b) =>
  b.addEventListener("click", () => b.closest(".modal").classList.add("hidden")));

// ---- live state ---------------------------------------------------------
function connect() {
  let ws;
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  try { ws = new WebSocket(`${scheme}://${location.host}/ws`); } catch { return poll(); }
  ws.onmessage = (ev) => render(JSON.parse(ev.data));
  ws.onclose = () => setTimeout(connect, 1500);
  ws.onerror = () => ws.close();
}
async function poll() {
  try { render(await api("GET", "/api/state")); } catch { /* server away */ }
  setTimeout(poll, 1000);
}

let shownAlertId = 0;
function showFeedPopup(alert) {
  $("feedTitle").textContent = alert.title
    || (alert.level === "error" ? "ODIN feed problem" : "ODIN feed back");
  $("feedText").textContent = alert.text;
  $("feedModal").classList.remove("hidden");
}

function render(s) {
  state = s;
  $("clock").textContent = new Date(s.time * 1000).toLocaleTimeString();
  const odinOn = !!(s.odin && s.odin.connected);
  const accts = s.accounts || [];
  const mtOn = accts.filter((a) => a.connected).length;
  $("chipOdin").textContent = "ODIN " + (odinOn ? "connected" : "not connected");
  $("chipOdin").className = "chip " + (odinOn ? "ok" : "bad");
  $("chipMt").textContent = `MT5 ${mtOn}/${accts.length} connected`;
  $("chipMt").className = "chip " + (accts.length && mtOn === accts.length ? "ok" : mtOn ? "warn" : "bad");
  $("autoBanner").classList.toggle("hidden", !s.orders_on);
  const badge = $("modeBadge");
  badge.textContent = s.mode === "demo" ? "Demo data" : "Live";
  badge.className = "badge " + s.mode;
  const ob = $("ordersBtn");
  if (s.orders_on) {
    ob.textContent = "Auto trading: ON";
    ob.className = "btn on";
  } else if (s.feed_state === "lost") {
    ob.textContent = "Auto trading: OFF (ODIN feed lost)";
    ob.className = "btn feedlost";
  } else if (s.feed_state === "frozen") {
    ob.textContent = "Auto trading: OFF (ODIN price frozen)";
    ob.className = "btn feedlost";
  } else if (s.feed_state === "back") {
    ob.textContent = "Auto trading: OFF - feed back, press to turn ON";
    ob.className = "btn feedback";
  } else {
    ob.textContent = "Auto trading: OFF";
    ob.className = "btn off";
  }
  if (s.alert && s.alert.id !== shownAlertId) {
    shownAlertId = s.alert.id;
    showFeedPopup(s.alert);
  }
  $("ordersSwitch").checked = s.orders_on;
  $("ordersHelp").textContent = s.mode === "demo"
    ? "Demo mode: when ON, fills are simulated. Nothing is sent to MT5."
    : "When ON, every signal sends a real MT5 order automatically. Starts OFF on every Desk start.";
  $("odinInfo").textContent = `NSE Futures · ODIN · ${s.odin.connected ? "Connected" : "Not connected"}`
    + ` · ${s.mode === "demo" ? "Demo tick feed" : "Live tick feed"} · ${s.odin.symbols} symbols`;
  $("odinConnect").textContent = s.odin.connected ? "Connected" : "Connect";
  $("odinConnect").disabled = s.odin.connected;
  $("odinDisconnect").disabled = !s.odin.connected;
  const up = s.accounts.filter((a) => a.connected).length;
  $("mtInfo").textContent = `mt5rest bridge · ${up}/${s.accounts.length} connected`;
  renderCards(s.pairs);
  if (s.log_id !== lastLogId) loadLogs();
}

function renderCards(pairs) {
  const filter = $("search").value.trim().toUpperCase();
  const online = new Set((state ? state.accounts : []).filter((a) => a.connected).map((a) => a.id));
  const seen = new Set();
  let hidden = 0;
  for (const p of pairs) {
    seen.add(p.id);
    let c = cards.get(p.id);
    if (!c) { c = buildCard(p); cards.set(p.id, c); $("cards").append(c.el); }
    updateCard(c, p);
    const text = `${p.odin_symbol} ${p.mt_symbol} ${p.account_name}`.toUpperCase();
    // Cards of a disconnected account stay saved but are not shown.
    const offline = !online.has(p.account_id);
    if (offline) hidden++;
    c.el.classList.toggle("hidden", offline || (!!filter && !text.includes(filter)));
  }
  for (const [id, c] of cards) if (!seen.has(id)) { c.el.remove(); cards.delete(id); }
  $("empty").classList.toggle("hidden", pairs.length > 0);
  $("hiddenNote").textContent = hidden
    ? `${hidden} card(s) hidden: their MT5 account is disconnected. Connect the account to show them.` : "";
  $("hiddenNote").classList.toggle("hidden", !hidden);
}
$("removeAllBtn").addEventListener("click", async () => {
  const n = state ? state.pairs.length : 0;
  if (!n) { alert("There are no cards to remove."); return; }
  if (!confirm(`Remove all ${n} card(s) from the watchlist?\n\nAccounts stay connected. This cannot be undone.`)) return;
  await api("DELETE", "/api/watch").catch((e) => alert(e.message));
});

function sideBlock(title) {
  const live = h("span", { class: "live", text: "● LIVE" });
  const bid = h("div", { class: "px-val", text: "–" }), ask = h("div", { class: "px-val", text: "–" });
  const ltp = h("div", { class: "ltp", text: "LTP –" });
  const el = h("div", { class: "side" },
    h("div", { class: "side-head" }, h("span", { text: title }), live),
    h("div", { class: "px-row" },
      h("div", { class: "px" }, h("div", { class: "px-label", text: "BID" }), bid),
      h("div", { class: "px" }, h("div", { class: "px-label", text: "ASK" }), ask)),
    ltp);
  return { el, live, bid, ask, ltp };
}

function paramBox(pairId, field, unit, step) {
  const input = h("input", { type: "number", step, min: "0" });
  const btn = h("button", { title: "Save", text: "✓" });
  const save = async () => {
    try {
      await api("PATCH", `/api/watch/${pairId}`, { [field]: Number(input.value) });
      input.dataset.dirty = "";
      btn.classList.add("saved");
      setTimeout(() => btn.classList.remove("saved"), 1200);
    } catch (e) { alert(e.message); }
  };
  input.addEventListener("input", () => { input.dataset.dirty = "1"; });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") save(); });
  btn.addEventListener("click", save);
  return { el: h("div", { class: "param" }, input, h("span", { class: "unit", text: unit }), btn), input };
}

function buildCard(p) {
  const pairText = h("span", { class: "card-pair" });
  const head = h("div", { class: "card-head" },
    h("span", { class: "card-sym", text: p.odin_symbol }),
    h("span", { class: "vs", text: "VS MT5" }), pairText,
    h("button", { class: "x", title: "Remove", text: "×", onclick: async () => {
      if (confirm(`Remove ${p.odin_symbol} vs ${p.mt_symbol}?`))
        await api("DELETE", `/api/watch/${p.id}`).catch((e) => alert(e.message));
    } }));
  const odin = sideBlock("ODIN"), mt = sideBlock("MT API");
  const bidDiff = h("div", { class: "diff-val", text: "–" }), askDiff = h("div", { class: "diff-val", text: "–" });
  const spread = paramBox(p.id, "spread_pct", "%", "0.01");
  const qty = paramBox(p.id, "qty", "qty", "any");
  const minutes = paramBox(p.id, "minutes", "min", "1");
  const status = h("div", { class: "status" });
  const el = h("div", { class: "card" }, head,
    h("div", { class: "sides" }, odin.el, mt.el),
    h("div", { class: "diffs" },
      h("div", {}, h("div", { class: "diff-label", text: "BID DIFF" }), bidDiff),
      h("div", {}, h("div", { class: "diff-label", text: "ASK DIFF" }), askDiff)),
    h("div", { class: "params" }, spread.el, qty.el, minutes.el), status);
  return { el, pairText, odin, mt, bidDiff, askDiff, spread, qty, minutes, status };
}

function setSide(side, q) {
  side.bid.textContent = q ? fmt(q.bid) : "–";
  side.ask.textContent = q ? fmt(q.ask) : "–";
  side.ltp.textContent = "LTP " + (q && q.ltp ? fmt(q.ltp) : "–");
  side.live.textContent = q && q.live ? "● LIVE" : "● NO DATA";
  side.live.classList.toggle("stale", !(q && q.live));
}
function setDiff(el, v) {
  el.textContent = v === null ? "–" : (v < 0 ? "-₹" : "₹") + Math.abs(v).toFixed(2);
  el.className = "diff-val " + (v === null ? "" : v >= 0 ? "pos" : "neg");
}
function setInput(input, v) {
  if (document.activeElement !== input && !input.dataset.dirty) input.value = v;
}
function updateCard(c, p) {
  c.pairText.textContent = `${p.account_name} · ${p.mt_symbol}`;
  setSide(c.odin, p.odin); setSide(c.mt, p.mt);
  setDiff(c.bidDiff, p.bid_diff); setDiff(c.askDiff, p.ask_diff);
  setInput(c.spread.input, p.spread_pct); setInput(c.qty.input, p.qty); setInput(c.minutes.input, p.minutes);
  c.status.replaceChildren(
    `gap ${fmt(p.gap)} · threshold ${fmt(p.threshold)} · `, h("b", { text: p.state }),
    p.last_action ? ` · last: ${p.last_action}` : "");
}
$("search").addEventListener("input", () => state && renderCards(state.pairs));

// ---- orders switch ------------------------------------------------------
async function setOrders(enabled) {
  if (enabled && state && state.mode === "live" &&
      !confirm("Turn AUTO TRADING ON?\n\nFrom now on, every signal sends a real MT5 order automatically, "
               + "on the connected accounts, with the quantity set on each card.")) {
    $("ordersSwitch").checked = false; return;
  }
  try { await api("POST", "/api/orders", { enabled }); }
  catch (e) { alert(e.message); $("ordersSwitch").checked = false; }
}
$("ordersBtn").addEventListener("click", () => setOrders(!(state && state.orders_on)));
$("autoBannerOff").addEventListener("click", () => setOrders(false));
$("logoutBtn").addEventListener("click", async () => {
  await fetch("/api/logout", { method: "POST" });
  location.href = "/login";
});
$("ordersSwitch").addEventListener("change", (e) => setOrders(e.target.checked));
$("odinConnect").addEventListener("click", () => api("POST", "/api/odin/connect").catch((e) => alert(e.message)));
$("odinDisconnect").addEventListener("click", () => api("POST", "/api/odin/disconnect").catch((e) => alert(e.message)));
$("odinReconnect").addEventListener("click", async () => {
  try {
    await api("POST", "/api/odin/disconnect");
    await api("POST", "/api/odin/connect");
  } catch (e) { alert("ODIN reconnect failed: " + e.message); }
});

// ---- logs ---------------------------------------------------------------
// ---- voice alerts (browser speech; works offline, nothing is sent anywhere) ----
let voiceOn = false, voiceLast = 0;
function speak(text) {
  if (!voiceOn || !("speechSynthesis" in window)) return;
  speechSynthesis.speak(new SpeechSynthesisUtterance(text));
}
$("voiceBtn").addEventListener("click", () => {
  voiceOn = !voiceOn;
  voiceLast = lastLogId;                       // only speak what happens from now on
  $("voiceBtn").textContent = "Voice alerts: " + (voiceOn ? "ON" : "OFF");
  if (voiceOn) speak("Voice alerts on");
});
function announce(row) {
  const m = row.message || "", sym = row.symbol || "";
  if (row.level === "SIG") {
    const side = (m.match(/SIGNAL(?: \(orders OFF\))? (BUY|SELL)/) || [])[1];
    if (!side) return;
    const off = m.includes("orders OFF");
    speak(`${side.toLowerCase()} signal, ${sym}${off ? ", auto trading is off, no order sent" : ""}`);
  } else if (row.level === "OK" && m.includes("ticket")) {
    const side = (m.match(/^(BUY|SELL)/) || [])[1] || "";
    speak(`${side.toLowerCase()} order placed, ${sym}`);
  } else if (row.level === "ERR" && m.includes("failed")) {
    const side = (m.match(/^(BUY|SELL)/) || [])[1] || "";
    speak(`${side.toLowerCase()} order failed, ${sym}`);
  }
}

async function loadLogs() {
  try {
    const rows = await api("GET", `/api/logs?after=${lastLogId}`);
    if (!rows.length) return;
    lastLogId = rows[rows.length - 1].id;
    if (voiceOn) rows.filter((r) => r.id > voiceLast).forEach(announce);
    voiceLast = Math.max(voiceLast, lastLogId);
    logs = logs.concat(rows).slice(-2000);
    renderLogs();
  } catch { /* retry on next state */ }
}
function renderLogs() {
  const level = $("logLevel").value;
  const rows = logs.filter((r) => r.id > logHideBelow && (!level || r.level === level)).slice(-500).reverse();
  $("logBody").replaceChildren(...rows.map((r) => h("tr", {},
    h("td", { text: new Date(r.ts * 1000).toLocaleTimeString() }),
    h("td", {}, h("span", { class: "lvl " + r.level, text: r.level })),
    h("td", { text: r.symbol || "–" }), h("td", { text: r.message }))));
}
$("logLevel").addEventListener("change", renderLogs);
$("logClear").addEventListener("click", () => { logHideBelow = lastLogId; renderLogs(); });

// ---- trade history ------------------------------------------------------
let tradeRows = [];
async function loadTrades() {
  try { tradeRows = await api("GET", "/api/trades?limit=500"); } catch { return; }
  fillTradeAccounts();
  renderTrades();
}
function renderTrades() {
  const st = $("tradeStatus").value, q = $("tradeSearch").value.trim().toUpperCase();
  const acct = $("tradeAccount").value;
  const rows = tradeRows.filter((r) => (!acct || r.account === acct) && (!st || r.status === st) &&
    (!q || `${r.symbol} ${r.mt_symbol} ${r.account}`.toUpperCase().includes(q)));
  const colour = { FILLED: "pos", "DEMO FILL": "pos", FAILED: "neg", "NOT FILLED": "neg", BLOCKED: "" };
  $("tradeBody").replaceChildren(...rows.map((r) => h("tr", {},
    h("td", { text: new Date(r.ts * 1000).toLocaleString() }),
    h("td", { text: r.account }),
    h("td", { text: r.mt_symbol }),
    h("td", {}, h("span", { class: "lvl " + (r.side === "BUY" ? "OK" : "ERR"), text: r.side })),
    h("td", { text: String(r.qty) }),
    h("td", { text: r.price ? Number(r.price).toFixed(2) : "–" }),
    h("td", { text: r.ticket || "–" }),
    h("td", {}, h("b", { class: colour[r.status] || "", text: r.status })),
    h("td", { text: r.error || (r.mode === "demo" ? "simulated" : "") }))));
  $("tradeEmpty").classList.toggle("hidden", rows.length > 0);
}
$("tradeStatus").addEventListener("change", renderTrades);
$("tradeAccount").addEventListener("change", renderTrades);
function fillTradeAccounts() {
  const cur = $("tradeAccount").value;
  const names = [...new Set((state ? state.accounts : []).map((a) => a.name))];
  $("tradeAccount").replaceChildren(h("option", { value: "", text: "All accounts" }),
    ...names.map((n) => h("option", { value: n, text: n })));
  $("tradeAccount").value = names.includes(cur) ? cur : "";
}
$("tradeSearch").addEventListener("input", renderTrades);
setInterval(() => { if (!$("view-trades").classList.contains("hidden")) loadTrades(); }, 2000);

// ---- settings -----------------------------------------------------------
async function loadSettings() {
  const s = await api("GET", "/api/settings");
  $("intervalInput").value = s.interval_ms;
  $("connBody").replaceChildren(...Object.entries(s.connection).map(([k, v]) =>
    h("tr", {}, h("td", { text: k }), h("td", { text: String(v) }))));
}
$("intervalSave").addEventListener("click", async () => {
  try { await api("POST", "/api/settings", { interval_ms: Number($("intervalInput").value) }); }
  catch (e) { alert(e.message); }
});

// ---- Add Stock modal ----------------------------------------------------
let odinSymbols = [], mtEntries = [], odinPicked = new Set(), mtPicked = null, focusOdin = null, odinMonths = {};
const MONTH_RE = "(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)";
// Month letters (JAN) of the MT5 symbol suffix: ABBJAN -> JAN, LEADDEC26 -> DEC.
function mtMonth(s) {
  const m = new RegExp(MONTH_RE + "(\\d{2})?$", "i").exec((s || "").trim());
  return m ? m[1].toUpperCase() : null;
}
// The expiry the dialog is working on, e.g. JAN (from the ODIN expiry selector).
function selMonth() {
  const v = $("odinExpiry") ? $("odinExpiry").value : "";
  return (v || "").slice(0, 3) || expiryCode;
}
// ODIN symbols under the expiry selector and the search box. Select all only uses these.
function visibleOdin() {
  const f = $("odinSearch").value.trim().toUpperCase();
  const m = selMonth();
  const tagged = Object.keys(odinMonths).length > 0;   // no tags (demo, no ODIN file): no month filter
  return odinSymbols.filter((s) => s.includes(f) && (!tagged || (odinMonths[s] || "").slice(0, 3) === m));
}
function escRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
// MT5 contracts for one ODIN stock, from every loaded account. Each entry keeps its account.
function contractsFor(sym) {
  const re = new RegExp("^" + escRe(sym) + "[-_ ]?" + MONTH_RE + "\\d{0,2}$", "i");
  // Plain names (no month) whose front name is this stock, whatever the suffix. Same rule as the server.
  return mtEntries.filter((e) => re.test(e.sym) || (!mtMonth(e.sym) && baseName(e.sym) === sym));
}
// Front name of a broker symbol: PIDILITIND _I -> PIDILITIND, ABB/01 -> ABB. Same as the server.
function baseName(s) {
  const m = /^[A-Z0-9&]+/.exec((s || "").trim().toUpperCase());
  return m ? m[0] : "";
}
// A plain-name contract (ABB or ABB/01) with no month: shown under "Only JAN" too.
function isPlainName(sym) {
  return !mtMonth(sym) && odinSymbols.includes(baseName(sym));
}
function defaultContract(sym) {
  return contractsFor(sym).find((e) => mtMonth(e.sym) === selMonth()) || null;
}
function sameEntry(a, b) { return !!a && !!b && a.sym === b.sym && a.acct === b.acct; }
function focusSymbol(sym) {
  focusOdin = sym; odinPicked.add(sym); mtPicked = defaultContract(sym);
  drawOdin(); drawMt();
}
function drawOdin() {
  const all = visibleOdin();
  $("odinAllLabel").textContent = `Select all shown (${all.length})`;
  $("odinAll").checked = all.length > 0 && all.every((s) => odinPicked.has(s));
  $("mtAll").checked = $("odinAll").checked;
  const rows = all.slice(0, 400);
  $("odinList").replaceChildren(...rows.map((s) => {
    const box = h("input", { type: "checkbox" });
    box.checked = odinPicked.has(s);
    box.addEventListener("change", () => { box.checked ? odinPicked.add(s) : odinPicked.delete(s); drawMt(); });
    const name = h("span", { text: s, onclick: () => focusSymbol(s) });
    const code = odinMonths[s] || "";
    const ok = code.slice(0, 3) === expiryCode;
    const tag = code ? h("span", { class: "chip " + (ok ? "ok" : "warn"), text: code,
                                   title: ok ? "Matches the expiry Desk uses" : "Different from the expiry Desk uses (" + expiryCode + ")" })
                     : h("span", { class: "chip", text: "no futures" });
    return h("div", { class: "item" + (s === focusOdin ? " sel" : "") }, box, name, tag);
  }));
}
function entryRow(e, onpick) {
  return h("div", { class: "item" + (sameEntry(e, mtPicked) ? " sel" : ""), text: `${e.sym}  ·  ${e.name}`,
                    onclick: () => { mtPicked = e; drawMt(); } });
}
function drawMt() {
  if (focusOdin) {
    // One ODIN stock is clicked: its MT5 contracts from all accounts, A-Z, with the match.
    const list = contractsFor(focusOdin);
    $("mtExpiry").closest("label").style.display = "none";
    $("mtList").replaceChildren(...list.map((e) => entryRow(e)));
    if (!list.length) $("mtList").replaceChildren(h("div", { class: "empty", text: `No ${focusOdin} contract on the chosen account(s)` }));
    $("mtHint").textContent = `ODIN ${focusOdin} vs MTAPI ${mtPicked ? mtPicked.sym + " (" + mtPicked.name + ")" : "(pick one)"}`;
    return;
  }
  $("mtExpiry").closest("label").style.display = "";
  const f = $("mtSearch").value.trim().toUpperCase();
  const onlyExpiry = $("mtExpiry").checked;
  const rows = mtEntries
    .filter((e) => e.sym.toUpperCase().includes(f))
    .filter((e) => !onlyExpiry || mtMonth(e.sym) === selMonth() || isPlainName(e.sym))
    .slice(0, 400);
  $("mtList").replaceChildren(...rows.map((e) => entryRow(e)));
  if (!rows.length) {
    const msg = !mtEntries.length
      ? "No symbols loaded for the chosen account(s). Check the account is connected, then reopen Add Stock."
      : `The chosen account(s) have ${mtEntries.length} symbols, but none contains ${selMonth()}. `
        + "Untick \"Only " + selMonth() + " contracts\" to see them all.";
    $("mtList").replaceChildren(h("div", { class: "empty", text: msg }));
  }
  $("mtExpiryLabel").textContent = `Only ${selMonth()} contracts (${mtEntries.length} symbols loaded)`;
  $("mtHint").textContent = odinPicked.size > 1 || !mtPicked
    ? `Each ODIN symbol is matched to its ${selMonth()} contract automatically (ABB -> ABB${selMonth()}).`
    : `Selected: ${mtPicked.sym} (${mtPicked.name}) for ${[...odinPicked][0]}.`;
}
async function loadMtSymbols() {
  mtEntries = []; mtPicked = null; drawMt();
  const sel = $("mtAccount").value;
  const accts = (state ? state.accounts : []).filter((a) => a.connected && (sel === "ALL" || a.id === sel));
  await Promise.all(accts.map(async (a) => {
    try {
      const list = await api("GET", `/api/accounts/${encodeURIComponent(a.id)}/symbols`);
      list.forEach((s) => mtEntries.push({ sym: s, acct: a.id, name: a.name }));
    } catch (e) { $("addMsg").textContent = e.message; }
  }));
  mtEntries.sort((x, y) => x.sym.localeCompare(y.sym) || x.name.localeCompare(y.name));
  if (focusOdin) mtPicked = defaultContract(focusOdin);
  drawMt();
}
$("addStockBtn").addEventListener("click", async () => {
  $("addMsg").textContent = ""; odinPicked = new Set(); $("odinAll").checked = false; focusOdin = null;
  $("odinSearch").value = ""; $("mtSearch").value = "";
  $("addModal").classList.remove("hidden");
  expiryCode = (await api("GET", "/api/expiry").catch(() => ({ expiry: "DEC" }))).expiry;
  odinSymbols = await api("GET", "/api/odin/symbols").catch(() => []);
  odinMonths = await api("GET", "/api/odin/symbol-months").catch(() => ({}));
  $("odinCount").textContent = `ODIN — pick first (${odinSymbols.length} symbols)`;
  const codes = [...new Set(Object.values(odinMonths))].sort();
  $("odinExpiry").replaceChildren(...codes.map((c) => h("option", { value: c, text: c })));
  $("odinExpiry").value = codes.find((c) => c.slice(0, 3) === expiryCode) || codes[0] || "";
  drawOdin();
  const connected = (state ? state.accounts : []).filter((a) => a.connected);
  $("mtAccount").replaceChildren(
    h("option", { value: "ALL", text: `All accounts (A–Z) · ${connected.length}` }),
    ...connected.map((a) => h("option", { value: a.id, text: a.name })));
  $("mtAccount").value = "ALL";
  loadMtSymbols();
});
$("odinSearch").addEventListener("input", drawOdin);
$("odinExpiry").addEventListener("change", () => {
  // Picks from another expiry are dropped, so only the chosen month can be added.
  const shown = new Set(visibleOdin());
  odinPicked = new Set([...odinPicked].filter((s) => shown.has(s)));
  focusOdin = null; drawOdin(); drawMt();
});
$("mtAll").addEventListener("change", (e) => {
  visibleOdin().forEach((s) => (e.target.checked ? odinPicked.add(s) : odinPicked.delete(s)));
  drawOdin(); drawMt();
});
$("mtSearch").addEventListener("input", drawMt);
$("mtExpiry").addEventListener("change", drawMt);
$("mtAccount").addEventListener("change", loadMtSymbols);
$("odinAll").addEventListener("change", (e) => {
  // Select all only touches the symbols shown under the expiry filter and search.
  visibleOdin().forEach((s) => (e.target.checked ? odinPicked.add(s) : odinPicked.delete(s)));
  focusOdin = null; drawOdin(); drawMt();
});
$("addConfirm").addEventListener("click", async () => {
  const picks = [...odinPicked];
  if (!picks.length) { $("addMsg").textContent = "Pick at least one ODIN symbol."; return; }
  // One stock with a contract clicked: that contract and its account are used.
  let account = $("mtAccount").value, mt_symbol = "";
  if (picks.length === 1 && mtPicked && contractsFor(picks[0]).some((e) => sameEntry(e, mtPicked))) {
    account = mtPicked.acct; mt_symbol = mtPicked.sym;
  } else if (account === "ALL") {
    $("addMsg").textContent = "Pick one account in the drop-down to add several stocks, or click a contract for one stock.";
    return;
  }
  if (!account) { $("addMsg").textContent = "Connect an MT5 account first (Manage MT5 Accounts)."; return; }
  try {
    const r = await api("POST", "/api/watch", { odin_symbols: picks, account_id: account, mt_symbol, expiry: selMonth() });
    if (r.missing && r.missing.length) {
      const shown = r.missing.slice(0, 8).join(", ") + (r.missing.length > 8 ? ` +${r.missing.length - 8} more` : "");
      alert(`Added ${r.added}. No ${selMonth()} contract on this account for: ${shown}`);
    }
    if (r.added) $("addModal").classList.add("hidden");
    else $("addMsg").textContent = "Nothing added: those pairs are already on the watchlist.";
  } catch (e) { $("addMsg").textContent = e.message; }
});

// ---- Manage MT5 Accounts modal -----------------------------------------
function drawAccounts() {
  const list = state ? state.accounts : [];
  $("acctList").replaceChildren(...list.map((a) => {
    const cd = h("select", { class: "input narrow", title: "Cool-down per stock" },
      ...[0, 10, 20, 30, 40, 60].map((s) => {
        const o = h("option", { value: String(s), text: s ? `Cool-down ${s}s` : "Cool-down off" });
        o.selected = s === a.cooldown_s; return o;
      }));
    cd.addEventListener("change", () =>
      api("PATCH", `/api/accounts/${encodeURIComponent(a.id)}`, { cooldown_s: Number(cd.value) })
        .catch((e) => alert(e.message)));
    // Read-only: the open MT5 positions of this account, netted per symbol.
    const holdBox = h("div", { class: "hidden" });
    const holdBtn = h("button", { class: "btn", text: "Holdings", title: "Open positions on this account (read-only)",
      onclick: async () => {
        holdBox.classList.remove("hidden");
        holdBox.replaceChildren(h("div", { class: "set-help", text: "Loading…" }));
        try {
          const r = await api("GET", `/api/accounts/${encodeURIComponent(a.id)}/holdings`);
          const rows = r.holdings || [];
          const head = ["Symbol", "Net lots", "Buy", "Sell", "Positions", "Profit"];
          holdBox.replaceChildren(rows.length
            ? h("table", { class: "table small" },
                h("tr", {}, ...head.map((t) => h("th", { text: t }))),
                ...rows.map((x) => h("tr", {},
                  h("td", { text: x.symbol }), h("td", { text: String(x.net) }),
                  h("td", { text: String(x.buy) }), h("td", { text: String(x.sell) }),
                  h("td", { text: String(x.positions) }), h("td", { text: String(x.profit) }))))
            : h("div", { class: "set-help", text: "No open positions on this account." }));
        } catch (e) { holdBox.replaceChildren(h("div", { class: "msg", text: e.message })); }
      } });
    // Per-account Auto. Starts OFF on every Desk start; needs the global switch too.
    const autoBtn = h("button", { class: "btn " + (a.auto ? "btn-green" : "btn-red"),
      text: a.auto ? "Auto: ON" : "Auto: OFF",
      title: a.investor ? "Investor (read-only) accounts cannot trade" : "Send this account's orders when Auto trading is ON",
      onclick: async () => {
        const turnOn = !a.auto;
        if (turnOn && !confirm(`Turn Auto ON for ${a.name}?\n\nOrders go to this account only while the global Auto trading switch is also ON.`)) return;
        await api("PATCH", `/api/accounts/${encodeURIComponent(a.id)}/auto`, { auto: turnOn })
          .catch((e) => alert(e.message));
        setTimeout(drawAccounts, 300);
      } });
    autoBtn.disabled = !!a.investor;   // set as a property: an attribute would stay "disabled" even when false
    const posBtn = h("button", { class: "btn", text: "Positions", title: "Open positions and Close",
      onclick: () => openPositions(a) });
    // Reconnect keeps the cards and timers. The password is typed here, sent once, never stored.
    const rcBox = h("div", { class: "hidden" });
    const rcBtn = h("button", { class: "btn", text: "Reconnect", title: "Reconnect this account (keeps cards)",
      onclick: () => rcBox.classList.toggle("hidden") });
    const pw = h("input", { class: "input", type: "password", placeholder: "MT5 password", autocomplete: "new-password" });
    const useProxy = h("input", { type: "checkbox" });
    const pHost = h("input", { class: "input", placeholder: "Proxy host (ip / dns)" });
    const pPort = h("input", { class: "input narrow", placeholder: "Port", type: "number", min: "1", max: "65535" });
    const pUser = h("input", { class: "input", placeholder: "Proxy username (optional)", autocomplete: "off" });
    const pPass = h("input", { class: "input", type: "password", placeholder: "Proxy password (optional)", autocomplete: "new-password" });
    const proxyBox = h("div", { class: "hidden" }, h("div", { class: "toolbar" }, pHost, pPort), h("div", { class: "toolbar" }, pUser, pPass));
    useProxy.addEventListener("change", () => proxyBox.classList.toggle("hidden", !useProxy.checked));
    const rcMsg = h("span", { class: "msg" });
    const rcGo = h("button", { class: "btn btn-green", text: "Reconnect with password",
      onclick: async () => {
        if (!pw.value) { rcMsg.textContent = "Type the MT5 password."; return; }
        const body = { password: pw.value };
        if (useProxy.checked) {
          body.proxy_host = pHost.value.trim();
          body.proxy_port = Number(pPort.value || 0);
          body.proxy_user = pUser.value.trim();
          body.proxy_password = pPass.value;
        }
        rcMsg.textContent = "Connecting…";
        try {
          await api("POST", `/api/accounts/${encodeURIComponent(a.id)}/reconnect`, body);
          pw.value = ""; pPass.value = "";
          rcMsg.textContent = "Reconnected. Cards kept. Auto is OFF for this account; turn it ON yourself.";
          setTimeout(drawAccounts, 300);
        } catch (e) { rcMsg.textContent = e.message; }
        finally { pw.value = ""; pPass.value = ""; body.password = ""; }
      } });
    rcBox.replaceChildren(h("div", { class: "set-help", text: "Reconnect with the same login and server. Cards, timers and Auto stay. Auto turns OFF." }),
      h("div", { class: "toolbar" }, pw, h("label", { class: "chk" }, useProxy, " Use SOCKS5 proxy")), proxyBox,
      h("div", { class: "toolbar" }, rcGo, h("span", { class: "spacer" }), rcMsg));
    return h("div", { class: "acct" },
      h("div", { class: "acct-top" },
        h("span", { class: "acct-name", text: a.name }),
        h("span", { class: "pill", text: a.connected ? "CONNECTED" : "OFFLINE" }),
        a.investor ? h("span", { class: "pill ro", text: "INVESTOR · READ-ONLY" }) : "",
        h("span", { class: "spacer" }), cd, autoBtn, posBtn, holdBtn, rcBtn,
        h("button", { class: "btn btn-red", text: "Disconnect", onclick: async () => {
          const cards = state ? state.pairs.filter((p) => p.account_id === a.id) : [];
          const stocks = new Set(cards.map((p) => p.odin_symbol)).size;
          if (!confirm(`Disconnect ${a.name}?\n\nThis deletes ${stocks} stock(s) and ${cards.length} card(s) on this account from the watchlist. It cannot be undone.`)) return;
          await api("DELETE", `/api/accounts/${encodeURIComponent(a.id)}`).catch((e) => alert(e.message));
          setTimeout(drawAccounts, 300);
        } })),
      h("div", { class: "acct-sub", text: `#${a.login} · ${a.server}${a.currency ? " · " + a.currency : ""}`
        + (a.proxy ? ` · SOCKS5 ${a.proxy.host}:${a.proxy.port}` : "") }),
      a.reason ? h("div", { class: "msg", text: "OFFLINE: " + a.reason }) : "",
      holdBox, rcBox);
  }));
}
// ---- Positions per account (Close is confirmed and sends a real order) --------
let posAcct = null, posTimer = null;
function openPositions(a) {
  posAcct = a; $("posTitle").textContent = `Positions — ${a.name} (#${a.login})`;
  $("posMsg").textContent = ""; $("posModal").classList.remove("hidden");
  loadPositions();
  clearInterval(posTimer); posTimer = setInterval(loadPositions, 5000);
}
async function loadPositions() {
  if (!posAcct || $("posModal").classList.contains("hidden")) return;
  try {
    const r = await api("GET", `/api/accounts/${encodeURIComponent(posAcct.id)}/positions`);
    const rows = r.positions || [];
    $("posEmpty").classList.toggle("hidden", rows.length > 0);
    $("posBody").replaceChildren(...rows.map((p) => {
      const vol = h("input", { class: "input narrow", type: "number", min: "0", step: "any", value: String(p.volume), title: "Lots to close (0 = all)" });
      return h("tr", {},
        h("td", { text: String(p.ticket) }), h("td", { text: p.symbol }),
        h("td", {}, h("span", { class: "lvl " + (p.side === "BUY" ? "OK" : "ERR"), text: p.side })),
        h("td", { text: String(p.volume) }), h("td", { text: String(p.open_price) }),
        h("td", { class: p.profit >= 0 ? "pos" : "neg", text: String(p.profit) }),
        h("td", {}, vol, h("button", { class: "btn btn-red", text: "Close", onclick: () => closePosition(p, Number(vol.value || 0)) })));
    }));
  } catch (e) { $("posMsg").textContent = e.message; }
}
async function closePosition(p, volume) {
  const lots = volume > 0 ? volume : p.volume;
  if (!confirm(`Close ${lots} of ${p.symbol} (${p.side}) on ${posAcct.name}, ticket ${p.ticket}?\n\nThis sends a REAL close order to the broker.`)) return;
  try {
    const r = await api("POST", `/api/accounts/${encodeURIComponent(posAcct.id)}/positions/${p.ticket}/close`, { volume });
    $("posMsg").textContent = r.status === "FILLED" ? "Closed." : "Close sent, not confirmed. Check MT5.";
  } catch (e) { $("posMsg").textContent = e.message; }
  loadPositions(); loadTrades();
}
$("posRefresh").addEventListener("click", loadPositions);
$("proxyOn").addEventListener("change", (e) => {
  $("proxyBox").classList.toggle("hidden", !e.target.checked);
});
$("manageBtn").addEventListener("click", () => {
  $("acctMsg").textContent = ""; drawAccounts(); $("acctModal").classList.remove("hidden");
});
$("acctAdd").addEventListener("click", async () => {
  const form = $("acctForm"), f = form.elements;
  const body = { name: f.name.value, login: f.login.value.trim(), password: f.password.value,
                 server: f.server.value.trim(), investor: f.investor.checked };
  if ($("proxyOn").checked) {
    body.proxy_host = f.proxy_host.value.trim();
    body.proxy_port = Number(f.proxy_port.value || 0);
    body.proxy_user = f.proxy_user.value.trim();
    body.proxy_password = f.proxy_password.value;
    if (!body.proxy_host || !body.proxy_port) {
      $("acctMsg").textContent = "Proxy needs a host and a port."; return;
    }
  }
  f.password.value = "";
  f.proxy_password.value = "";                     // do not keep it in the page
  $("acctMsg").textContent = "Connecting…"; $("acctAdd").disabled = true;
  try {
    await api("POST", "/api/accounts", body);
    form.reset(); $("acctMsg").textContent = "";
    setTimeout(drawAccounts, 300);
  } catch (e) { $("acctMsg").textContent = e.message; }
  finally { body.password = ""; body.proxy_password = ""; $("acctAdd").disabled = false; }
});

connect();

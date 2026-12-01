"use strict";
/* HV-FTMS single-page UI. All dynamic values are inserted with textContent (no innerHTML) to prevent XSS. */

const $ = (sel, root = document) => root.querySelector(sel);
const state = { token: sessionStorage.getItem("token"), user: JSON.parse(sessionStorage.getItem("user") || "null"), accounts: [] };

function el(tag, attrs = {}, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v === true) node.setAttribute(k, "");
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  for (const kid of kids.flat()) node.append(kid instanceof Node ? kid : document.createTextNode(kid ?? ""));
  return node;
}
const money = (v, cur = "INR") => new Intl.NumberFormat("en-IN", { style: "currency", currency: cur }).format(Number(v));
const fmtTime = (s) => (s ? new Date(s).toLocaleString() : "—");
const uuid = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), 3500);
}

async function api(path, { method = "GET", body, headers = {}, auth = true } = {}) {
  const h = { ...headers };
  if (body !== undefined) h["Content-Type"] = "application/json";
  if (auth && state.token) h["Authorization"] = "Bearer " + state.token;
  const res = await fetch(path, { method, headers: h, body: body !== undefined ? JSON.stringify(body) : undefined });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (res.status === 401 && auth) { logout(); throw new Error("Session expired. Please log in again."); }
  return { status: res.status, ok: res.ok, data };
}
function errText(r) {
  const d = r.data && r.data.detail;
  if (Array.isArray(d)) return d.map((e) => `${(e.loc || []).slice(1).join(".")}: ${e.msg}`).join("\n");
  return d || `Request failed (${r.status})`;
}
const badge = (status, label) => el("span", { class: "badge b-" + String(status).toLowerCase() }, label || status);

/* ---------------------------------------------------------------- auth */
function setSession(data) {
  state.token = data.access_token; state.user = { username: data.username, role: data.role };
  sessionStorage.setItem("token", state.token); sessionStorage.setItem("user", JSON.stringify(state.user));
}
function logout() {
  state.token = null; state.user = null; sessionStorage.clear(); location.hash = "#/login"; render();
}
$("#logout").addEventListener("click", logout);

function viewAuth(app) {
  let mode = "login";
  const err = el("div", { class: "err" });
  const user = el("input", { id: "u", autocomplete: "username", required: true, minlength: 3, maxlength: 32 });
  const pass = el("input", { id: "p", type: "password", autocomplete: "current-password", required: true, minlength: 8, maxlength: 72 });
  const submit = el("button", { class: "btn", type: "submit" }, "Log in");
  const hint = el("div", { class: "hint" });
  const tabLogin = el("button", { type: "button", class: "btn active" }, "Log in");
  const tabReg = el("button", { type: "button", class: "btn" }, "Create account");
  function setMode(m) {
    mode = m; err.textContent = "";
    tabLogin.classList.toggle("active", m === "login"); tabReg.classList.toggle("active", m === "register");
    submit.textContent = m === "login" ? "Log in" : "Register & get simulated funds";
    pass.autocomplete = m === "login" ? "current-password" : "new-password";
    hint.textContent = m === "register" ? "8–72 characters. A demo account with simulated opening funds is created for you." : "";
  }
  tabLogin.onclick = () => setMode("login"); tabReg.onclick = () => setMode("register");
  const form = el("form", { class: "card auth", onsubmit: async (e) => {
    e.preventDefault(); err.textContent = ""; submit.disabled = true;
    try {
      const r = await api(`/api/auth/${mode}`, { method: "POST", auth: false, body: { username: user.value.trim(), password: pass.value } });
      if (!r.ok) { err.textContent = errText(r); return; }
      setSession(r.data); location.hash = "#/shop"; render();
    } catch (ex) { err.textContent = ex.message; } finally { submit.disabled = false; }
  } },
    el("h1", {}, "HV-FTMS"),
    el("div", { class: "hint" }, "High-Volume Financial Transaction Management System — simulated funds only."),
    el("div", { class: "tabs", style: "margin-top:14px" }, tabLogin, tabReg),
    el("label", { for: "u" }, "Username"), user,
    el("label", { for: "p" }, "Password"), pass, hint, err,
    el("div", { class: "actions" }, submit));
  app.append(form); setMode("login");
}

/* ---------------------------------------------------------------- accounts */
async function loadAccounts() {
  const r = await api("/api/accounts");
  state.accounts = r.ok ? r.data : [];
  return state.accounts;
}

async function viewAccounts(app) {
  app.append(el("h1", {}, "Your accounts"));
  const accts = await loadAccounts();
  const grid = el("div", { class: "grid" });
  for (const a of accts) {
    grid.append(el("div", { class: "card acct" },
      el("div", { class: "num" }, a.account_number),
      el("div", { class: "bal" }, money(a.balance, a.currency)),
      el("div", { class: "hint" }, "Opened " + fmtTime(a.created_at)),
      el("div", { class: "actions" },
        el("button", { class: "btn light", onclick: () => (location.hash = "#/transfer?from=" + a.account_number) }, "Transfer"),
        el("button", { class: "btn light", onclick: () => (location.hash = "#/history?account=" + a.account_number) }, "History"))));
  }
  app.append(grid);
  if (state.user.role !== "admin") {
    app.append(el("button", { class: "btn", onclick: async () => {
      const r = await api("/api/accounts", { method: "POST" });
      toast(r.ok ? "New account opened" : errText(r)); if (r.ok) render();
    } }, "Open another account"));
  }
  const recent = el("div", { class: "card", style: "margin-top:16px" }, el("h2", {}, "Recent transactions"));
  app.append(recent);
  const r = await api("/api/transfers?limit=8");
  if (r.ok) recent.append(transferTable(r.data.items));
}

/* ---------------------------------------------------------------- transfer */
function viewTransfer(app, params) {
  app.append(el("h1", {}, "New transfer"));
  const box = el("div");
  app.append(box);
  const accounts = state.accounts;
  let draft = { source: params.get("from") || "", dest: "", amount: "", desc: "" };

  async function stepForm(msg) {
    if (!accounts.length) await loadAccounts();
    box.replaceChildren();
    const sel = el("select", { id: "src", required: true }, state.accounts.map((a) => el("option", { value: a.account_number, selected: a.account_number === draft.source }, `${a.account_number} — ${money(a.balance, a.currency)}`)));
    const dest = el("input", { id: "dst", required: true, maxlength: 20, placeholder: "e.g. ACC1234567890", value: draft.dest, autocomplete: "off" });
    const amt = el("input", { id: "amt", required: true, inputmode: "decimal", pattern: "^\\d{1,12}(\\.\\d{1,2})?$", placeholder: "0.00", value: draft.amount });
    const desc = el("input", { id: "desc", maxlength: 140, placeholder: "Optional note", value: draft.desc });
    const mode = el("select", { id: "mode" }, el("option", { value: "sync" }, "Instant posting"), el("option", { value: "async" }, "Queue for background processing (Kafka)"));
    const err = el("div", { class: "err" }, msg || "");
    box.append(el("form", { class: "card", onsubmit: (e) => {
      e.preventDefault();
      draft = { source: sel.value, dest: dest.value.trim().toUpperCase(), amount: amt.value.trim(), desc: desc.value.trim(), mode: mode.value };
      if (draft.source === draft.dest) { err.textContent = "Source and destination must differ."; return; }
      if (!(Number(draft.amount) > 0)) { err.textContent = "Enter an amount greater than zero."; return; }
      stepConfirm();
    } },
      el("label", { for: "src" }, "From account"), sel,
      el("label", { for: "dst" }, "Recipient account number"), dest,
      el("div", { class: "row" }, el("div", {}, el("label", { for: "amt" }, "Amount (INR)"), amt), el("div", {}, el("label", { for: "mode" }, "Processing"), mode)),
      el("label", { for: "desc" }, "Note"), desc, err,
      el("div", { class: "actions" }, el("button", { class: "btn", type: "submit" }, "Review transfer"))));
  }

  function stepConfirm() {
    // One Idempotency-Key per confirmation screen: a double-click or network retry can never post twice.
    const key = uuid();
    box.replaceChildren();
    const err = el("div", { class: "err" });
    const go = el("button", { class: "btn", onclick: async () => {
      go.disabled = true; err.textContent = "";
      try {
        const r = await api("/api/transfers?mode=" + (draft.mode || "sync"), { method: "POST", headers: { "Idempotency-Key": key },
          body: { source_account: draft.source, destination_account: draft.dest, amount: draft.amount, description: draft.desc || null } });
        if (r.data && r.data.reference) return stepResult(r.data, r.status);
        err.textContent = errText(r); go.disabled = false;
      } catch (ex) { err.textContent = ex.message + "\nIf unsure, press Confirm again: the same request is never applied twice."; go.disabled = false; }
    } }, "Confirm & send");
    box.append(el("div", { class: "card confirm" }, el("h2", {}, "Please confirm"),
      el("dl", {}, el("dt", {}, "From"), el("dd", { class: "mono" }, draft.source),
        el("dt", {}, "Recipient"), el("dd", { class: "mono" }, draft.dest),
        el("dt", {}, "Amount"), el("dd", {}, money(draft.amount)),
        el("dt", {}, "Currency"), el("dd", {}, "INR"),
        el("dt", {}, "Note"), el("dd", {}, draft.desc || "—")),
      err, el("div", { class: "actions" }, go, el("button", { class: "btn light", onclick: () => stepForm() }, "Edit"))));
  }

  function stepResult(t, httpStatus) {
    box.replaceChildren();
    const statusSlot = el("span");
    const paint = (tr, accepted) => statusSlot.replaceChildren(badge(tr.status, accepted && tr.status === "PENDING" ? "ACCEPTED · PENDING" : tr.status));
    paint(t, httpStatus === 202);
    const note = el("div", { class: "hint" });
    note.textContent = t.status === "FAILED" ? "Not posted: " + t.failure_reason : t.idempotent_replay ? "This request was already processed; no new transfer was created." : "";
    box.append(el("div", { class: "card confirm" }, el("h2", {}, t.status === "FAILED" ? "Transfer failed" : "Transfer received"),
      el("dl", {}, el("dt", {}, "Reference"), el("dd", { class: "mono" }, t.reference),
        el("dt", {}, "Status"), el("dd", {}, statusSlot),
        el("dt", {}, "Amount"), el("dd", {}, money(t.amount, t.currency)),
        el("dt", {}, "To"), el("dd", { class: "mono" }, t.destination_account)),
      note, el("div", { class: "actions" },
        el("button", { class: "btn", onclick: () => { draft = { source: t.source_account, dest: "", amount: "", desc: "" }; stepForm(); } }, "New transfer"),
        el("button", { class: "btn light", onclick: () => (location.hash = "#/history") }, "View history"))));
    if (t.status === "PENDING") {  // background processing: poll until the worker has posted it
      let n = 0;
      const timer = setInterval(async () => {
        if (!document.body.contains(statusSlot) || ++n > 40) return clearInterval(timer);
        const r = await api("/api/transfers/" + t.reference);
        if (r.ok && r.data.status !== "PENDING") { paint(r.data, false); if (r.data.status === "FAILED") note.textContent = "Not posted: " + r.data.failure_reason; clearInterval(timer); }
      }, 1500);
    }
  }
  stepForm();
}

/* ---------------------------------------------------------------- history */
function transferTable(items, onReverse) {
  const me = state.user.username;
  void me;
  const mine = new Set(state.accounts.map((a) => a.account_number));
  const head = el("tr", {}, ["Time", "Reference", "From", "To", "Amount", "Status", "Note", onReverse ? "" : null].filter((x) => x !== null).map((h, i) => el("th", { class: h === "Amount" ? "num" : "" }, h)));
  const body = items.map((t) => {
    const out = mine.has(t.source_account), inn = mine.has(t.destination_account);
    const amountCls = out && !inn ? "num out" : inn && !out ? "num in" : "num";
    const sign = out && !inn ? "−" : inn && !out ? "+" : "";
    const cells = [el("td", {}, fmtTime(t.created_at)), el("td", { class: "mono" }, t.reference), el("td", { class: "mono" }, t.source_account),
      el("td", { class: "mono" }, t.destination_account), el("td", { class: amountCls }, sign + money(t.amount, t.currency)),
      el("td", {}, badge(t.status)), el("td", {}, t.failure_reason || t.description || "")];
    if (onReverse) cells.push(el("td", {}, t.status === "COMPLETED" && !t.description?.startsWith("Reversal of") ? el("button", { class: "btn light", onclick: () => onReverse(t) }, "Reverse") : ""));
    return el("tr", {}, cells);
  });
  if (!items.length) return el("div", { class: "hint" }, "No transactions found.");
  return el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, head), el("tbody", {}, body)));
}

async function viewHistory(app, params) {
  app.append(el("h1", {}, "Transaction history"));
  await loadAccounts();
  const f = { reference: params.get("reference") || "", account: params.get("account") || "", status: "", date_from: "", date_to: "", offset: 0 };
  const limit = 15;
  const results = el("div");
  const mk = (id, label, type = "text", extra = {}) => el("div", {}, el("label", { for: id }, label), el("input", { id, type, value: f[id.replace("f-", "")] || "", ...extra }));
  const status = el("select", { id: "f-status" }, ["", "COMPLETED", "PENDING", "FAILED", "REVERSED"].map((s) => el("option", { value: s }, s || "Any status")));
  const inputs = { reference: mk("f-reference", "Reference"), account: mk("f-account", "Account number"), date_from: mk("f-date_from", "From date", "date"), date_to: mk("f-date_to", "To date", "date") };

  async function load() {
    const q = new URLSearchParams({ limit, offset: f.offset });
    for (const k of ["reference", "account", "status", "date_from", "date_to"]) if (f[k]) q.set(k, f[k]);
    const r = await api("/api/transfers?" + q);
    results.replaceChildren();
    if (!r.ok) return results.append(el("div", { class: "err" }, errText(r)));
    const { items, total } = r.data;
    const isAdmin = state.user.role === "admin";
    results.append(transferTable(items, isAdmin ? async (t) => {
      if (!confirm(`Reverse ${t.reference}? A linked reversal entry will be posted; history is kept.`)) return;
      const rr = await api(`/api/transfers/${t.reference}/reverse`, { method: "POST", body: {} });
      toast(rr.ok ? "Reversal posted: " + rr.data.reference : errText(rr)); load();
    } : null));
    const prev = el("button", { class: "btn light", disabled: f.offset === 0, onclick: () => { f.offset = Math.max(0, f.offset - limit); load(); } }, "← Previous");
    const next = el("button", { class: "btn light", disabled: f.offset + limit >= total, onclick: () => { f.offset += limit; load(); } }, "Next →");
    results.append(el("div", { class: "pager" }, prev, el("span", {}, `${total ? f.offset + 1 : 0}–${Math.min(f.offset + limit, total)} of ${total}`), next));
  }
  app.append(el("form", { class: "card", onsubmit: (e) => {
    e.preventDefault();
    for (const k of Object.keys(inputs)) f[k] = $("input", inputs[k]).value.trim();
    f.status = status.value; f.offset = 0; load();
  } }, el("div", { class: "row" }, inputs.reference, inputs.account, el("div", {}, el("label", { for: "f-status" }, "Status"), status)),
    el("div", { class: "row" }, inputs.date_from, inputs.date_to), el("div", { class: "actions" }, el("button", { class: "btn", type: "submit" }, "Search"))),
    el("div", { class: "card" }, results));
  await load();
}

/* ---------------------------------------------------------------- admin */
async function viewAdmin(app) {
  if (state.user.role !== "admin") { app.append(el("div", { class: "card err" }, "Administrator access required.")); return; }
  app.append(el("h1", {}, "Administration dashboard"));
  const stats = el("div", { class: "grid stats" }); const body = el("div");
  app.append(stats, body);

  async function refresh() {
    const [m, rc, au, dl] = await Promise.all([api("/api/admin/metrics"), api("/api/admin/reconciliation"), api("/api/admin/audit?limit=25"), api("/api/admin/dead-letters")]);
    if (!m.ok) { body.replaceChildren(el("div", { class: "err" }, errText(m))); return; }
    const d = m.data, tile = (label, value, sub) => el("div", { class: "card stat" }, el("div", { class: "label" }, label), el("div", { class: "value" }, String(value)), el("div", { class: "sub" }, sub || ""));
    stats.replaceChildren(
      tile("Throughput", d.throughput_per_sec_1m + "/s", `${d.completed_last_minute} in last minute`),
      tile("Posting latency p95", d.posting_latency_ms.p95 + " ms", `p50 ${d.posting_latency_ms.p50} ms · n=${d.posting_latency_ms.samples}`),
      tile("Failed (1h)", d.failed_last_hour, "validation / funds"),
      tile("Outbox lag", d.outbox_lag_seconds + " s", `${d.outbox_pending} unpublished`),
      tile("Dead letters", d.dead_letters_open, "awaiting review"),
      tile("Orders", Object.values(d.orders_by_status || {}).reduce((a, b) => a + b, 0), Object.entries(d.orders_by_status || {}).map(([k, v]) => `${k}: ${v}`).join(" · ")),
      tile("Low stock", d.low_stock_products, "products with ≤ 10 units"),
      tile("Fraud alerts", d.fraud_open ?? 0, "AI-flagged, awaiting review"),
      tile("Users", d.users, Object.entries(d.transfers_by_status).map(([k, v]) => `${k}: ${v}`).join(" · ")));
    body.replaceChildren();

    const max = Math.max(1, ...d.daily.map((x) => x.completed));
    body.append(el("div", { class: "card" }, el("h2", {}, "Completed transfers per day (reporting read model)"),
      d.daily.length ? [el("div", { class: "bars" }, d.daily.map((x) => el("div", { class: "bar", style: `height:${(x.completed / max) * 100}%`, title: `${x.day}: ${x.completed} completed, volume ${x.volume}` }, el("span", {}, x.completed)))),
        el("div", { class: "barlabels" }, d.daily.map((x) => el("div", {}, x.day.slice(5))))] : el("div", { class: "hint" }, "No data yet. The background worker fills this from Kafka events.")));

    if (rc.ok) {
      const r = rc.data;
      body.append(el("div", { class: "card" }, el("h2", {}, "Reconciliation"),
        el("div", { class: r.ok ? "recon-ok" : "recon-bad" }, r.ok ? "✔ Ledger balanced" : "✖ Differences found"),
        el("div", { class: "hint" }, `${r.checked_accounts} accounts checked · global balance sum ${r.global_balance_sum} (must be 0.00) · ${r.account_mismatches.length} account mismatches · ${r.unbalanced_transfers.length} unbalanced transfers`),
        r.ok ? "" : el("pre", {}, JSON.stringify({ accounts: r.account_mismatches, transfers: r.unbalanced_transfers }, null, 2))));
    }
    if (au.ok) {
      body.append(el("div", { class: "card" }, el("h2", {}, "Audit trail (latest 25)"), el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Time", "Actor", "Action", "Entity", "Outcome", "Detail"].map((h) => el("th", {}, h)))),
        el("tbody", {}, au.data.map((a) => el("tr", {}, el("td", {}, fmtTime(a.created_at)), el("td", {}, a.actor), el("td", {}, a.action), el("td", { class: "mono" }, a.entity || ""), el("td", {}, a.outcome), el("td", {}, a.detail || ""))))))));
    }
    if (dl.ok && dl.data.length) {
      body.append(el("div", { class: "card" }, el("h2", {}, "Dead-letter events"), el("div", { class: "table-wrap" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Time", "Event", "Error", "Reviewed", ""].map((h) => el("th", {}, h)))),
        el("tbody", {}, dl.data.map((x) => el("tr", {}, el("td", {}, fmtTime(x.created_at)), el("td", { class: "mono" }, x.event_id || "—"), el("td", {}, x.error.slice(0, 80)), el("td", {}, x.reviewed ? "yes" : "no"),
          el("td", {}, x.reviewed ? "" : el("button", { class: "btn light", onclick: async () => { await api(`/api/admin/dead-letters/${x.id}/review`, { method: "POST" }); refresh(); } }, "Mark reviewed")))))))));
    }
  }
  await refresh();
  clearInterval(viewAdmin._t);
  viewAdmin._t = setInterval(() => { if (location.hash.startsWith("#/admin")) refresh(); else clearInterval(viewAdmin._t); }, 5000);
}

/* ---------------------------------------------------------------- router */
const routes = { accounts: viewAccounts, transfer: viewTransfer, history: viewHistory, admin: viewAdmin, ...(typeof storeRoutes !== "undefined" ? storeRoutes : {}), ...(typeof aiRoutes !== "undefined" ? aiRoutes : {}) };

async function render() {
  const app = $("#app"); app.replaceChildren();
  const [pathPart, query = ""] = (location.hash.replace(/^#\//, "") || "").split("?");
  const params = new URLSearchParams(query);
  const authed = !!state.token && !!state.user;
  $("#topbar").hidden = !authed;
  if (!authed) { viewAuth(app); return; }
  $("#who").textContent = `${state.user.username} (${state.user.role})`;
  $("#nav-admin").hidden = state.user.role !== "admin";
  $("#nav-products").hidden = state.user.role !== "admin";
  $("#nav-ailab").hidden = state.user.role !== "admin";
  if (typeof updateCartBadge === "function") updateCartBadge();
  const route = routes[pathPart] ? pathPart : "shop";
  document.querySelectorAll("nav a").forEach((a) => a.classList.toggle("active", a.dataset.route === route));
  try { await routes[route](app, params); }
  catch (ex) { app.append(el("div", { class: "card err" }, ex.message)); }
}
window.addEventListener("hashchange", render);
render();

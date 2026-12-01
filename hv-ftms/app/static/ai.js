"use strict";
/* AI screens: assistant, insights, recommendations and the administrator's AI Lab.
   Loaded before app.js; helpers (el, api, money, badge, state, toast, errText, fmtTime, Cart) are used at call time.
   All dynamic text is inserted with textContent (no innerHTML). */

const SVGNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}, ...kids) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  for (const kid of kids.flat()) n.append(kid instanceof Node ? kid : document.createTextNode(String(kid ?? "")));
  return n;
}
const pct = (v, d = 1) => (v == null ? "—" : (Number(v) * 100).toFixed(d) + "%");
const inr = (v) => "₹" + Number(v).toLocaleString("en-IN", { maximumFractionDigits: 0 });

/* ---------------------------------------------------------------- charts */
function barChart(data, { width = 640, height = 190, series = ["value"], colors = ["var(--brand-2)"], labelKey = "label", format = inr, projection = null } = {}) {
  const pad = { l: 8, r: 8, t: 14, b: 26 };
  const all = projection ? [...data, projection] : data;
  const totals = all.map((d) => series.reduce((a, s) => a + (Number(d[s]) || 0), 0));
  const max = Math.max(1, ...totals);
  const bw = (width - pad.l - pad.r) / all.length;
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart", role: "img" });
  all.forEach((d, i) => {
    let y = height - pad.b;
    series.forEach((s, j) => {
      const h = ((Number(d[s]) || 0) / max) * (height - pad.t - pad.b);
      if (h > 0) root.append(svg("rect", { x: pad.l + i * bw + bw * 0.15, y: y - h, width: bw * 0.7, height: h, rx: 3,
        style: `fill:${colors[j % colors.length]}` + (d.projected ? ";opacity:.45" : ""), "stroke-dasharray": d.projected ? "4 3" : "0",
        stroke: d.projected ? "var(--brand-2)" : "none" }, svg("title", {}, `${d[labelKey]}: ${format(d[s])}`)));
      y -= h;
    });
    root.append(svg("text", { x: pad.l + i * bw + bw / 2, y: height - 8, "text-anchor": "middle", class: "ct" }, d[labelKey]));
    if (totals[i] > 0) root.append(svg("text", { x: pad.l + i * bw + bw / 2, y: y - 3, "text-anchor": "middle", class: "ct" }, format(totals[i])));
  });
  return root;
}

function lineChart(history, forecast, { width = 640, height = 210 } = {}) {
  const pad = { l: 34, r: 8, t: 10, b: 24 };
  const pts = [...history.map((d) => ({ ...d, f: false })), ...forecast.map((d) => ({ ...d, f: true }))];
  const max = Math.max(1, ...pts.map((p) => p.units)) * 1.1;
  const x = (i) => pad.l + (i / (pts.length - 1)) * (width - pad.l - pad.r);
  const y = (v) => height - pad.b - (v / max) * (height - pad.t - pad.b);
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart", role: "img" });
  for (let g = 0; g <= 4; g++) {
    const v = (max / 4) * g;
    root.append(svg("line", { x1: pad.l, x2: width - pad.r, y1: y(v), y2: y(v), class: "grid" }), svg("text", { x: pad.l - 4, y: y(v) + 3, "text-anchor": "end", class: "ct" }, Math.round(v)));
  }
  const path = (arr, off) => arr.map((p, i) => `${i ? "L" : "M"}${x(off + i).toFixed(1)},${y(p.units).toFixed(1)}`).join(" ");
  root.append(svg("path", { d: path(history, 0), class: "ln-hist" }));
  root.append(svg("path", { d: path([history[history.length - 1], ...forecast], history.length - 1), class: "ln-fc" }));
  root.append(svg("line", { x1: x(history.length - 1), x2: x(history.length - 1), y1: pad.t, y2: height - pad.b, class: "split" }));
  root.append(svg("text", { x: x(history.length - 1) - 4, y: pad.t + 8, "text-anchor": "end", class: "ct" }, "history"), svg("text", { x: x(history.length - 1) + 4, y: pad.t + 8, class: "ct" }, "forecast"));
  [0, Math.floor(pts.length / 2), pts.length - 1].forEach((i) => root.append(svg("text", { x: x(i), y: height - 8, "text-anchor": "middle", class: "ct" }, pts[i].date.slice(5))));
  return root;
}

function hbars(rows, { format = (v) => v } = {}) {
  const max = Math.max(1e-9, ...rows.map((r) => r.value));
  return el("div", { class: "hbars" }, rows.map((r) => el("div", { class: "hbar" },
    el("span", { class: "hl" }, r.label), el("span", { class: "hb" }, el("i", { style: `width:${(r.value / max) * 100}%` })), el("span", { class: "hv" }, format(r.value)))));
}

/* ---------------------------------------------------------------- recommendations */
function productCard(p, extra) {
  return el("div", { class: "card product" },
    el("div", { class: "pic" }, p.emoji), el("div", { class: "pcat" }, p.category || ""), el("div", { class: "pname" }, p.name),
    el("div", { class: "reason" }, "✨ " + (p.reason || "")), el("div", { class: "pprice" }, money(p.price)),
    el("button", { class: "btn", disabled: p.stock <= 0, onclick: () => { Cart.add({ id: p.id, name: p.name, price: p.price, emoji: p.emoji, stock: p.stock }); toast(`Added ${p.name} to cart`); if (extra) extra(); } }, "Add to cart"));
}

async function renderReco(container, title, cart) {
  const qs = new URLSearchParams({ limit: 6 });
  if (cart && cart.length) qs.set("cart", cart.join(","));
  const r = await api("/api/ai/recommendations?" + qs).catch(() => null);
  if (!r || !r.ok || !r.data.items.length) return;
  container.append(el("div", { class: "reco" }, el("h2", {}, title, el("span", { class: "aitag" }, "AI")), el("div", { class: "grid products" }, r.data.items.map((p) => productCard(p)))));
}

/* ---------------------------------------------------------------- assistant */
async function viewAssistant(app) {
  app.append(el("h1", {}, "AI Assistant ", el("span", { class: "aitag" }, "NLP")));
  const log = el("div", { class: "chatlog", "aria-live": "polite" });
  const chips = el("div", { class: "chips" });
  const input = el("input", { placeholder: "Ask about your balance, orders, products or spending…", maxlength: 300, autocomplete: "off", "aria-label": "Message" });
  const send = el("button", { class: "btn", type: "submit" }, "Send");

  function bubble(who, text, meta) {
    const b = el("div", { class: "msg " + who }, el("div", { class: "mtext" }, text));
    if (meta) b.append(meta);
    log.append(b); log.scrollTop = log.scrollHeight; return b;
  }
  function setChips(list) {
    chips.replaceChildren(...(list || []).map((s) => el("button", { type: "button", class: "chip", onclick: () => ask(s) }, s)));
  }
  async function ask(text) {
    text = (text || "").trim(); if (!text) return;
    bubble("me", text); input.value = ""; send.disabled = true;
    const thinking = bubble("bot", "…");
    try {
      const r = await api("/api/ai/assistant", { method: "POST", body: { message: text } });
      thinking.remove();
      if (!r.ok) { bubble("bot", errText(r)); return; }
      const d = r.data;
      const meta = el("div", { class: "mmeta" }, `intent: ${d.intent} · confidence ${(d.confidence * 100).toFixed(0)}%`);
      const b = bubble("bot", d.reply, meta);
      if (d.items && d.items.length) b.append(el("div", { class: "mitems" }, d.items.map((p) => el("div", { class: "mitem" }, el("span", {}, `${p.emoji} ${p.name} · ${money(p.price)}`),
        el("button", { class: "btn light", disabled: p.stock <= 0, onclick: () => { Cart.add(p); toast("Added to cart"); } }, "Add")))));
      setChips(d.suggestions);
    } catch (ex) { thinking.remove(); bubble("bot", ex.message); }
    finally { send.disabled = false; input.focus(); }
  }
  app.append(el("div", { class: "card chat" }, log, chips, el("form", { class: "chatform", onsubmit: (e) => { e.preventDefault(); ask(input.value); } }, input, send)),
    el("div", { class: "hint" }, "The assistant classifies what you ask with a trained NLP model (TF-IDF + logistic regression) and answers with your own data only."));
  bubble("bot", `Hi ${state.user.username}! Ask me about your balance, payments, orders, products or spending.`);
  setChips(["What is my balance?", "Show my recent transactions", "Recommend something for me", "How much did I spend this month?", "Where is my order?"]);
  input.focus();
}

/* ---------------------------------------------------------------- insights */
async function viewInsights(app) {
  app.append(el("h1", {}, "My insights ", el("span", { class: "aitag" }, "AI")));
  const r = await api("/api/ai/insights");
  if (!r.ok) { app.append(el("div", { class: "err" }, errText(r))); return; }
  const d = r.data;
  if (!d.has_data) {
    app.append(el("div", { class: "card" }, el("div", { class: "hint" }, d.message), el("div", { class: "actions" }, el("button", { class: "btn", onclick: () => (location.hash = "#/shop") }, "Go shopping"))));
  } else {
    const tr = d.trend, arrow = tr.direction === "rising" ? "↗" : tr.direction === "falling" ? "↘" : "→";
    app.append(el("div", { class: "grid stats" },
      el("div", { class: "card stat" }, el("div", { class: "label" }, "Your spending style"), el("div", { class: "value small" }, d.persona.persona), el("div", { class: "sub" }, `KMeans segment · confidence ${(d.persona.confidence * 100).toFixed(0)}%`)),
      el("div", { class: "card stat" }, el("div", { class: "label" }, "Trend"), el("div", { class: "value" }, `${arrow} ${tr.direction}`), el("div", { class: "sub" }, tr.direction === "steady" ? "no clear change" : `${tr.change_pct > 0 ? "+" : ""}${tr.change_pct}% over the period`)),
      el("div", { class: "card stat" }, el("div", { class: "label" }, "Expected next month"), el("div", { class: "value" }, inr(tr.next_month)), el("div", { class: "sub" }, "linear regression")),
      el("div", { class: "card stat" }, el("div", { class: "label" }, "This month so far"), el("div", { class: "value" }, inr(d.this_month)), el("div", { class: "sub" }, `${d.orders} orders · ${d.transfers} transfers (6 mo)`))));
    const bars = d.months.map((m) => ({ label: m.month.slice(2), shopping: m.shopping, transfers: m.transfers }));
    const proj = { label: "next", shopping: tr.next_month, transfers: 0, projected: true };
    app.append(el("div", { class: "card" }, el("h2", {}, "Monthly spending"),
      barChart(bars, { series: ["shopping", "transfers"], colors: ["var(--brand-2)", "#f59e0b"], projection: proj }),
      el("div", { class: "legend" }, el("span", {}, el("i", { style: "background:var(--brand-2)" }), "Shopping"), el("span", {}, el("i", { style: "background:#f59e0b" }), "Transfers sent"), el("span", {}, el("i", { class: "dash" }), "Projection"))));
    if (d.categories.length) app.append(el("div", { class: "card" }, el("h2", {}, "Where your shopping money goes"), hbars(d.categories.map((c) => ({ label: c.category, value: c.amount })), { format: inr })));
    app.append(el("div", { class: "card" }, el("h2", {}, "What the AI noticed"), el("ul", { class: "tips" }, d.tips.map((t) => el("li", {}, t)))));
  }
  const reco = el("div"); app.append(reco);
  await renderReco(reco, "Recommended for you");
}

/* ---------------------------------------------------------------- AI Lab (administrator) */
const MODEL_TITLES = {
  fraud: ["Fraud detection", "Random Forest + Isolation Forest"], recommender: ["Product recommender", "Item-item collaborative + TF-IDF content"],
  forecast: ["Demand forecasting", "Gradient Boosting, 14-day forecast"], insights: ["Spending insights", "KMeans segments + regression trend"],
  assistant: ["AI assistant", "TF-IDF + Logistic Regression (NLP)"],
};

function metricRows(c) {
  const m = c.metrics || {};
  if (c.name === "fraud") { const e = m.ensemble; return [["Precision", pct(e.precision)], ["Recall", pct(e.recall)], ["F1", e.f1], ["ROC-AUC", e.roc_auc], ["PR-AUC", e.pr_auc],
    ["Confusion (TP/FP/FN/TN)", `${e.confusion_matrix.tp}/${e.confusion_matrix.fp}/${e.confusion_matrix.fn}/${e.confusion_matrix.tn}`], ["Alert threshold", c.threshold], ["Trained on", `${m.train_size} samples (+${m.feedback_samples} reviewed)`]]; }
  if (c.name === "recommender") return [["Hit-rate@5", pct(m.hit_rate)], ["Popularity baseline", pct(m.popularity_baseline_hit_rate)], ["Lift", `${m.lift_over_popularity}×`], ["MRR", m.mrr], ["Baskets", `${m.train_baskets} (${m.real_baskets} real)`]];
  if (c.name === "forecast") return [["Error (WAPE)", pct(m.model.wape)], ["vs seasonal-naive", `${m.wape_improvement_vs_naive_pct}% better`], ["vs 7-day average", `${m.wape_improvement_vs_moving_average_pct}% better`], ["MAE (units/day)", m.model.mae], ["Products / hold-out", `${m.products} / ${m.holdout_days} days`]];
  if (c.name === "insights") return [["Segments (k)", m.chosen_k], ["Silhouette", m.silhouette], ["Adjusted Rand", m.adjusted_rand_vs_true_archetypes], ["Personas", (c.personas || []).join(", ")]];
  if (c.name === "assistant") return [["Intents", m.intents], ["Held-out accuracy", pct(m.heldout_accuracy)], ["Macro F1", m.heldout_macro_f1], ["Off-topic rejected", pct(m.out_of_scope_rejected)], ["Train / test sentences", `${m.train_sentences} / ${m.heldout_sentences}`]];
  return [];
}

async function viewAILab(app, params) {
  if (state.user.role !== "admin") { app.append(el("div", { class: "card err" }, "Administrator access required.")); return; }
  app.append(el("h1", {}, "AI Lab ", el("span", { class: "aitag" }, "ML")));
  const tabs = ["overview", "fraud", "forecast"]; let tab = params.get("tab") || "overview";
  const bar = el("div", { class: "tabs" }); const body = el("div");
  app.append(bar, body);
  const drawTabs = () => bar.replaceChildren(...tabs.map((t) => el("button", { class: "btn" + (t === tab ? " active" : ""), onclick: () => { tab = t; drawTabs(); show(); } }, t[0].toUpperCase() + t.slice(1))));
  const show = async () => { body.replaceChildren(el("div", { class: "hint" }, "Loading…")); try { await ({ overview, fraud, forecast })[tab](); } catch (ex) { body.replaceChildren(el("div", { class: "err" }, ex.message)); } };

  async function overview() {
    const r = await api("/api/ai/admin/overview"); if (!r.ok) throw new Error(errText(r));
    const f = r.data.fraud;
    body.replaceChildren(
      el("div", { class: "grid stats" },
        el("div", { class: "card stat" }, el("div", { class: "label" }, "Payments scored"), el("div", { class: "value" }, f.scored)),
        el("div", { class: "card stat" }, el("div", { class: "label" }, "Flagged"), el("div", { class: "value" }, f.flagged), el("div", { class: "sub" }, `${pct(f.flag_rate)} of payments`)),
        el("div", { class: "card stat" }, el("div", { class: "label" }, "Open alerts"), el("div", { class: "value" }, f.open)),
        el("div", { class: "card stat" }, el("div", { class: "label" }, "Reviewed precision"), el("div", { class: "value" }, f.reviewed_precision == null ? "—" : pct(f.reviewed_precision, 0)), el("div", { class: "sub" }, `${f.confirmed} confirmed · ${f.dismissed} dismissed`))),
      el("div", { class: "card" }, el("h2", {}, "Demo data"), el("div", { class: "hint" }, "Creates synthetic shoppers with months of history, scores every payment and plays out fraud scenarios, so every AI screen has something to show."),
        el("div", { class: "actions" }, el("button", { class: "btn", id: "demobtn", onclick: async (e) => { e.target.disabled = true; e.target.textContent = "Working… (about 30 s)"; const x = await api("/api/ai/admin/demo-data?users=10", { method: "POST" }); toast(x.ok ? `Created ${x.data.demo_users} users, ${x.data.orders} orders, ${x.data.transfers} transfers` : errText(x)); show(); } }, "Generate demo data"),
          el("button", { class: "btn light", onclick: async (e) => { e.target.disabled = true; e.target.textContent = "Retraining…"; const x = await api("/api/ai/admin/retrain", { method: "POST", body: { model: "all" } }); toast(x.ok ? "All models retrained" : errText(x)); show(); } }, "Retrain all models"))),
      ...r.data.models.map((c) => {
        const [title, algo] = MODEL_TITLES[c.name];
        return el("div", { class: "card" }, el("h2", {}, title, el("span", { class: "aitag" }, c.loaded ? "ready" : "not loaded")), el("div", { class: "hint" }, `${algo} · version ${c.version || "—"} · trained in ${c.seconds ?? "—"} s`),
          c.loaded ? el("div", { class: "kv" }, metricRows(c).map(([k, v]) => el("div", {}, el("span", {}, k), el("strong", {}, String(v))))) : "",
          c.importances ? [el("div", { class: "hint", style: "margin-top:10px" }, "What the fraud model relies on most (feature importance)"), hbars(c.importances.map((i) => ({ label: i.feature.replace(/_/g, " "), value: i.importance })), { format: (v) => pct(v) })] : "",
          el("div", { class: "actions" }, el("button", { class: "btn light", onclick: async (e) => { e.target.disabled = true; e.target.textContent = "Training…"; const x = await api("/api/ai/admin/retrain", { method: "POST", body: { model: c.name } }); toast(x.ok ? `${title} retrained` : errText(x)); show(); } }, "Retrain")));
      }));
  }

  async function fraud() {
    const [a, o] = await Promise.all([api("/api/ai/admin/fraud/alerts?status=OPEN"), api("/api/ai/admin/overview")]);
    if (!a.ok) throw new Error(errText(a));
    const review = async (id, decision, reverse) => {
      if (reverse && !confirm("Confirm fraud AND reverse the money? A linked reversal is posted; history is kept.")) return;
      const x = await api(`/api/ai/admin/fraud/alerts/${id}/review`, { method: "POST", body: { decision, reverse } });
      toast(x.ok ? (x.data.reversal ? `Marked fraud, reversed (${x.data.reversal})` : x.data.reversal_error ? `Marked fraud. Not reversed: ${x.data.reversal_error}` : decision === "CONFIRM" ? "Marked as fraud" : "Dismissed as false alarm") : errText(x)); show();
    };
    const rows = a.data.map((x) => el("tr", {}, el("td", {}, fmtTime(x.created_at)), el("td", {}, x.user), el("td", { class: "mono" }, x.order_reference || x.reference), el("td", { class: "num" }, money(x.amount)),
      el("td", {}, el("span", { class: "risk " + (x.risk >= 0.85 ? "r-hi" : "r-md") }, (x.risk * 100).toFixed(0) + "%")),
      el("td", { style: "white-space:normal;min-width:240px" }, x.reasons.join(" · ") || "Unusual pattern"),
      el("td", {}, el("button", { class: "btn light", onclick: () => review(x.id, "DISMISS", false) }, "False alarm"), " ", el("button", { class: "btn light", onclick: () => review(x.id, "CONFIRM", false) }, "Fraud"), " ", el("button", { class: "btn danger", onclick: () => review(x.id, "CONFIRM", true) }, "Fraud + reverse"))));
    const hist = o.ok ? o.data.fraud.histogram : [];
    const sim = simulator();
    body.replaceChildren(
      el("div", { class: "card" }, el("h2", {}, "Review queue ", el("span", { class: "aitag" }, `${a.data.length} open`)),
        rows.length ? el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, el("tr", {}, ["Time", "User", "Reference", "Amount", "Risk", "Why it was flagged", "Decision"].map((h) => el("th", {}, h)))), el("tbody", {}, rows)))
          : el("div", { class: "hint" }, "No open alerts. Generate demo data on the Overview tab to see examples."),
        el("div", { class: "hint" }, "Your decisions are saved as labels and used the next time the fraud model is retrained.")),
      hist.length ? el("div", { class: "card" }, el("h2", {}, "Risk score distribution"), barChart(hist.map((c, i) => ({ label: `${i * 10}-${i * 10 + 10}`, value: c })), { series: ["value"], format: (v) => String(v) }), el("div", { class: "hint" }, "Most payments score near 0. The long tail on the right is what gets reviewed.")) : "",
      sim);
  }

  function simulator() {
    const fields = { amount: ["Amount (₹)", 9000], user_avg: ["User's usual payment (₹)", 600], n_history: ["Past payments", 20], hour: ["Hour of day (0-23)", 2], n10: ["Payments in last 10 min", 0], balance_before: ["Balance before (₹)", 10000], recipient_age_hours: ["Recipient account age (hours)", 3] };
    const inputs = {}; const out = el("div", { class: "simout" });
    const rows = Object.entries(fields).map(([k, [label, v]]) => { inputs[k] = el("input", { id: "sim-" + k, type: "number", step: "any", value: v, required: true }); return el("div", {}, el("label", { for: "sim-" + k }, label), inputs[k]); });
    const isNew = el("input", { type: "checkbox", id: "sim-new", checked: true });
    return el("form", { class: "card", onsubmit: async (e) => {
      e.preventDefault();
      const body = { is_new_recipient: isNew.checked }; for (const k of Object.keys(fields)) body[k] = Number(inputs[k].value);
      const r = await api("/api/ai/admin/fraud/simulate", { method: "POST", body });
      out.replaceChildren(r.ok ? el("div", {}, el("div", { class: r.data.flagged ? "recon-bad" : "recon-ok" }, `${r.data.flagged ? "⚠ FLAGGED" : "✔ Looks normal"} · risk ${(r.data.risk * 100).toFixed(0)}% (threshold ${(r.data.threshold * 100).toFixed(0)}%)`),
        el("div", { class: "hint" }, `Classifier ${(r.data.classifier * 100).toFixed(0)}% · anomaly ${(r.data.anomaly * 100).toFixed(0)}%`), el("ul", { class: "tips" }, r.data.reasons.map((x) => el("li", {}, x)))) : el("div", { class: "err" }, errText(r)));
    } }, el("h2", {}, "What-if scorer ", el("span", { class: "aitag" }, "try the model")), el("div", { class: "hint" }, "Describe a payment and see how the fraud model judges it. The defaults describe a night-time account drain to a brand-new account."),
      el("div", { class: "row" }, rows), el("label", { for: "sim-new", style: "display:flex;gap:8px;align-items:center" }, isNew, "First payment to this recipient"),
      el("div", { class: "actions" }, el("button", { class: "btn", type: "submit" }, "Score this payment")), out);
  }

  async function forecast() {
    const r = await api("/api/ai/admin/forecast"); if (!r.ok) throw new Error(errText(r));
    const m = r.data.metrics, chart = el("div");
    const show1 = async (p) => { const x = await api("/api/ai/admin/forecast/" + p.id); if (!x.ok) return toast(errText(x)); chart.replaceChildren(el("div", { class: "card" }, el("h2", {}, `${p.emoji} ${p.name}`), lineChart(x.data.history, x.data.forecast),
      el("div", { class: "hint" }, `Stock ${x.data.advice.days_of_stock_left == null ? "—" : x.data.advice.days_of_stock_left + " days"} · expected ${x.data.advice.expected_daily_demand} units/day · suggested reorder ${x.data.advice.suggested_reorder_qty} units`))); chart.scrollIntoView({ behavior: "smooth", block: "nearest" }); };
    const lv = { CRITICAL: "b-failed", LOW: "b-pending", OK: "b-completed", OVERSTOCK: "b-shipped" };
    body.replaceChildren(
      el("div", { class: "card" }, el("h2", {}, "Demand forecast & restock advice ", el("span", { class: "aitag" }, "GBM")),
        el("div", { class: "hint" }, `Hold-out test: error ${pct(m.model.wape)} vs ${pct(m.baseline_seasonal_naive.wape)} for "same as last week" (${m.wape_improvement_vs_naive_pct}% better) and ${pct(m.baseline_moving_average_7d.wape)} for a 7-day average.`),
        el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, el("tr", {}, ["Product", "Stock", "Daily demand", "Days left", "14-day demand", "Reorder", "Level", ""].map((h) => el("th", {}, h)))),
          el("tbody", {}, r.data.products.map((p) => el("tr", {}, el("td", {}, `${p.emoji} ${p.name}`), el("td", { class: "num" }, String(p.stock)), el("td", { class: "num" }, String(p.expected_daily_demand)),
            el("td", { class: "num" }, p.days_of_stock_left == null ? "∞" : String(p.days_of_stock_left)), el("td", { class: "num" }, String(p.expected_demand_14d)), el("td", { class: "num" }, String(p.suggested_reorder_qty)),
            el("td", {}, el("span", { class: "badge " + lv[p.stock_level] }, p.stock_level)), el("td", {}, el("button", { class: "btn light", onclick: () => show1(p) }, "Chart")))))))), chart);
  }
  drawTabs(); await show();
}

const aiRoutes = { assistant: viewAssistant, insights: viewInsights, ailab: viewAILab };

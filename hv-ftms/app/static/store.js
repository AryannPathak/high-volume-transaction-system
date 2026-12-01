"use strict";
/* Shop views. Loaded BEFORE app.js; helpers (el, api, money, badge, state, toast ...) come from app.js and are only
   used when a view runs, after both scripts have loaded. All dynamic text is inserted with textContent. */

const Cart = {
  key() { return "cart:" + (state.user ? state.user.username : "guest"); },
  get() { try { return JSON.parse(localStorage.getItem(this.key()) || "{}"); } catch { return {}; } },
  save(c) { localStorage.setItem(this.key(), JSON.stringify(c)); updateCartBadge(); },
  add(p, n = 1) {
    const c = this.get(); const cur = c[p.id] ? c[p.id].qty : 0;
    c[p.id] = { qty: Math.min(cur + n, Math.min(50, p.stock)), name: p.name, price: p.price, emoji: p.emoji };
    this.save(c);
  },
  setQty(id, q) { const c = this.get(); if (!c[id]) return; if (q <= 0) delete c[id]; else c[id].qty = Math.min(q, 50); this.save(c); },
  clear() { this.save({}); },
  count() { return Object.values(this.get()).reduce((a, l) => a + l.qty, 0); },
  total() { return Object.values(this.get()).reduce((a, l) => a + Number(l.price) * l.qty, 0); },
};

function updateCartBadge() {
  const a = document.querySelector('nav a[data-route="cart"]');
  if (a && state.user) a.textContent = "Cart" + (Cart.count() ? ` (${Cart.count()})` : "");
}

/* ---------------------------------------------------------------- shop */
async function viewShop(app, params) {
  app.append(el("h1", {}, "Shop"));
  const f = { q: params.get("q") || "", category: params.get("category") || "" };
  const grid = el("div", { class: "grid products" });
  const q = el("input", { type: "search", placeholder: "Search products…", value: f.q, maxlength: 60 });
  const cat = el("select", {}, el("option", { value: "" }, "All categories"));
  const cats = await api("/api/store/categories", { auth: false });
  if (cats.ok) for (const c of cats.data) cat.append(el("option", { value: c, selected: c === f.category }, c));

  async function load() {
    const qs = new URLSearchParams({ limit: 100 });
    if (f.q) qs.set("q", f.q); if (f.category) qs.set("category", f.category);
    const r = await api("/api/store/products?" + qs, { auth: false });
    grid.replaceChildren();
    if (!r.ok) return grid.append(el("div", { class: "err" }, errText(r)));
    if (!r.data.length) return grid.append(el("div", { class: "hint" }, "No products match your search."));
    for (const p of r.data) {
      const out = p.stock <= 0;
      const stockTxt = out ? "Out of stock" : p.stock <= 10 ? `Only ${p.stock} left` : "In stock";
      grid.append(el("div", { class: "card product" },
        el("div", { class: "pic" }, p.emoji),
        el("div", { class: "pcat" }, p.category),
        el("div", { class: "pname" }, p.name),
        el("div", { class: "hint" }, p.description || ""),
        el("div", { class: "pprice" }, money(p.price)),
        el("div", { class: "stock " + (out ? "s-out" : p.stock <= 10 ? "s-low" : "s-ok") }, stockTxt),
        el("button", { class: "btn", disabled: out, onclick: () => { Cart.add(p); toast(`Added ${p.name} to cart`); } }, "Add to cart")));
    }
  }
  const form = el("form", { class: "card row", onsubmit: (e) => { e.preventDefault(); f.q = q.value.trim(); f.category = cat.value; load(); } },
    el("div", {}, q), el("div", {}, cat), el("button", { class: "btn", type: "submit", style: "flex:0 0 auto" }, "Search"));
  const reco = el("div");
  app.append(form, reco, grid);
  if (!f.q && !f.category && typeof renderReco === "function") renderReco(reco, "Recommended for you");
  await load();
}

/* ---------------------------------------------------------------- cart + checkout */
async function viewCart(app) {
  app.append(el("h1", {}, "Your cart"));
  const box = el("div"); app.append(box);
  const attempt = { sig: null, key: null };   // one Idempotency-Key per (cart, account); reused if the request is retried

  async function draw(message) {
    box.replaceChildren();
    const cart = Cart.get(); const ids = Object.keys(cart);
    if (message) box.append(message);
    if (!ids.length) { box.append(el("div", { class: "card" }, el("div", { class: "hint" }, "Your cart is empty."), el("div", { class: "actions" }, el("button", { class: "btn", onclick: () => (location.hash = "#/shop") }, "Browse products")))); return; }
    const rows = ids.map((id) => {
      const l = cart[id];
      return el("tr", {}, el("td", {}, `${l.emoji} ${l.name}`), el("td", { class: "num" }, money(l.price)),
        el("td", {}, el("div", { class: "qty" },
          el("button", { class: "btn light", onclick: () => { Cart.setQty(id, l.qty - 1); draw(); } }, "−"), el("span", {}, String(l.qty)),
          el("button", { class: "btn light", onclick: () => { Cart.setQty(id, l.qty + 1); draw(); } }, "+"))),
        el("td", { class: "num" }, money(Number(l.price) * l.qty)),
        el("td", {}, el("button", { class: "btn light", onclick: () => { Cart.setQty(id, 0); draw(); } }, "Remove")));
    });
    const accts = await loadAccounts();
    const sel = el("select", { id: "payacct" }, accts.map((a) => el("option", { value: a.account_number }, `${a.account_number} — ${money(a.balance, a.currency)}`)));
    const err = el("div", { class: "err" });
    const pay = el("button", { class: "btn", onclick: async () => {
      const items = ids.map((id) => ({ product_id: id, quantity: cart[id].qty }));
      const sig = JSON.stringify([sel.value, items]);
      if (attempt.sig !== sig) { attempt.sig = sig; attempt.key = uuid(); }
      pay.disabled = true; err.textContent = "";
      try {
        const r = await api("/api/store/orders", { method: "POST", headers: { "Idempotency-Key": attempt.key }, body: { source_account: sel.value, items } });
        if (r.ok) { Cart.clear(); return orderDone(r.data); }
        err.textContent = errText(r) + (r.status === 409 ? "\nPlease reduce the quantity or remove the item." : "");
      } catch (ex) { err.textContent = ex.message + "\nIf unsure, press Pay again: the same order is never charged twice."; }
      pay.disabled = false;
    } }, `Pay ${money(Cart.total())}`);
    box.append(el("div", { class: "card" }, el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, ["Item", "Price", "Qty", "Subtotal", ""].map((h) => el("th", {}, h)))), el("tbody", {}, rows))),
      el("div", { class: "total" }, "Total: ", el("strong", {}, money(Cart.total())))),
      el("div", { class: "card" }, el("h2", {}, "Pay from"), sel,
        el("div", { class: "hint" }, "Simulated funds. Stock is reserved and payment taken in one atomic step."), err,
        el("div", { class: "actions" }, pay, el("button", { class: "btn light", onclick: () => { Cart.clear(); draw(); } }, "Clear cart"))));
  }

  function orderDone(o) {
    box.replaceChildren(el("div", { class: "card confirm" }, el("h2", {}, "🎉 Order placed"),
      el("dl", {}, el("dt", {}, "Order"), el("dd", { class: "mono" }, o.reference),
        el("dt", {}, "Status"), el("dd", {}, badge(o.status)),
        el("dt", {}, "Paid"), el("dd", {}, money(o.total)),
        el("dt", {}, "Payment ref"), el("dd", { class: "mono" }, o.payment_reference || "—"),
        el("dt", {}, "Items"), el("dd", {}, o.items.map((i) => `${i.quantity}× ${i.name}`).join(", "))),
      el("div", { class: "actions" }, el("button", { class: "btn", onclick: () => (location.hash = "#/orders") }, "View my orders"),
        el("button", { class: "btn light", onclick: () => (location.hash = "#/shop") }, "Continue shopping"))));
  }
  const together = el("div"); app.append(together);
  if (typeof renderReco === "function" && Object.keys(Cart.get()).length) renderReco(together, "Frequently bought together", Object.keys(Cart.get()));
  await draw();
}

/* ---------------------------------------------------------------- orders */
async function viewOrders(app) {
  const isAdmin = state.user.role === "admin";
  app.append(el("h1", {}, isAdmin ? "All orders" : "My orders"));
  const status = el("select", {}, ["", "PAID", "SHIPPED", "DELIVERED", "REFUNDED"].map((s) => el("option", { value: s }, s || "Any status")));
  const out = el("div"); let offset = 0; const limit = 15;
  const act = (title, fn) => el("button", { class: "btn light", onclick: async () => { const r = await fn(); toast(r.ok ? "Done" : errText(r)); load(); } }, title);

  async function load() {
    const qs = new URLSearchParams({ limit, offset }); if (status.value) qs.set("status", status.value);
    const r = await api("/api/store/orders?" + qs);
    out.replaceChildren();
    if (!r.ok) return out.append(el("div", { class: "err" }, errText(r)));
    if (!r.data.items.length) return out.append(el("div", { class: "hint" }, "No orders yet."));
    const head = ["Placed", "Order", isAdmin ? "Customer" : null, "Items", "Total", "Status", isAdmin ? "Actions" : null].filter(Boolean);
    const rows = r.data.items.map((o) => el("tr", {},
      el("td", {}, fmtTime(o.created_at)), el("td", { class: "mono" }, o.reference), isAdmin ? el("td", {}, o.customer || "") : "",
      el("td", { style: "white-space:normal;min-width:200px" }, o.items.map((i) => `${i.quantity}× ${i.name}`).join(", ")),
      el("td", { class: "num" }, money(o.total)), el("td", {}, badge(o.status)),
      isAdmin ? el("td", {},
        o.status === "PAID" ? act("Ship", () => api(`/api/store/orders/${o.reference}/status`, { method: "POST", body: { status: "SHIPPED" } })) : "",
        o.status === "SHIPPED" ? act("Deliver", () => api(`/api/store/orders/${o.reference}/status`, { method: "POST", body: { status: "DELIVERED" } })) : "",
        o.status === "PAID" || o.status === "SHIPPED" ? act("Refund", async () => (confirm(`Refund ${o.reference}? Stock is restored and the payment is reversed in the ledger.`) ? api(`/api/store/orders/${o.reference}/refund`, { method: "POST", body: {} }) : { ok: false, data: { detail: "Cancelled" } })) : "") : ""));
    out.append(el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, el("tr", {}, head.map((h) => el("th", { class: h === "Total" ? "num" : "" }, h)))), el("tbody", {}, rows))),
      el("div", { class: "pager" },
        el("button", { class: "btn light", disabled: offset === 0, onclick: () => { offset = Math.max(0, offset - limit); load(); } }, "← Previous"),
        el("span", {}, `${offset + 1}–${Math.min(offset + limit, r.data.total)} of ${r.data.total}`),
        el("button", { class: "btn light", disabled: offset + limit >= r.data.total, onclick: () => { offset += limit; load(); } }, "Next →")));
  }
  status.addEventListener("change", () => { offset = 0; load(); });
  app.append(el("div", { class: "card" }, el("div", { class: "row" }, el("div", {}, el("label", {}, "Status"), status))), el("div", { class: "card" }, out));
  await load();
}

/* ---------------------------------------------------------------- admin: products */
async function viewProducts(app) {
  if (state.user.role !== "admin") { app.append(el("div", { class: "card err" }, "Administrator access required.")); return; }
  app.append(el("h1", {}, "Manage products"));
  const list = el("div");
  const patch = async (id, body) => { const r = await api("/api/store/products/" + id, { method: "PATCH", body }); toast(r.ok ? "Saved" : errText(r)); load(); };

  async function load() {
    const r = await api("/api/store/admin/products?limit=500");
    list.replaceChildren();
    if (!r.ok) return list.append(el("div", { class: "err" }, errText(r)));
    list.append(el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, ["", "SKU", "Name", "Category", "Price", "Stock", "Active", "Actions"].map((h) => el("th", {}, h)))),
      el("tbody", {}, r.data.map((p) => el("tr", {},
        el("td", {}, p.emoji), el("td", { class: "mono" }, p.sku), el("td", {}, p.name), el("td", {}, p.category),
        el("td", { class: "num" }, money(p.price)), el("td", { class: "num " + (p.stock <= 10 ? "out" : "") }, String(p.stock)), el("td", {}, p.is_active ? "yes" : "no"),
        el("td", {},
          el("button", { class: "btn light", onclick: () => patch(p.id, { add_stock: 100 }) }, "+100 stock"), " ",
          el("button", { class: "btn light", onclick: () => { const v = prompt("New price (INR)", p.price); if (v) patch(p.id, { price: v }); } }, "Price"), " ",
          el("button", { class: "btn light", onclick: () => patch(p.id, { is_active: !p.is_active }) }, p.is_active ? "Hide" : "Show"))))))));
  }

  const f = {}; const field = (id, label, attrs = {}) => { f[id] = el("input", { id: "np-" + id, required: true, ...attrs }); return el("div", {}, el("label", { for: "np-" + id }, label), f[id]); };
  const msg = el("div", { class: "err" });
  app.append(el("form", { class: "card", onsubmit: async (e) => {
    e.preventDefault(); msg.textContent = "";
    const r = await api("/api/store/products", { method: "POST", body: { sku: f.sku.value.trim(), name: f.name.value.trim(), category: f.category.value.trim(), price: f.price.value.trim(), stock: Number(f.stock.value), emoji: f.emoji.value.trim() || "🛒" } });
    if (!r.ok) { msg.textContent = errText(r); return; }
    toast("Product added"); e.target.reset(); load();
  } }, el("h2", {}, "Add product"),
    el("div", { class: "row" }, field("sku", "SKU", { maxlength: 32 }), field("name", "Name", { maxlength: 120 }), field("category", "Category", { maxlength: 40 })),
    el("div", { class: "row" }, field("price", "Price (INR)", { inputmode: "decimal", pattern: "^\\d{1,12}(\\.\\d{1,2})?$" }), field("stock", "Opening stock", { type: "number", min: 0, value: 100 }), field("emoji", "Emoji", { maxlength: 8, required: false })),
    msg, el("div", { class: "actions" }, el("button", { class: "btn", type: "submit" }, "Add product"))),
    el("div", { class: "card" }, el("h2", {}, "Catalogue"), list));
  await load();
}

const storeRoutes = { shop: viewShop, cart: viewCart, orders: viewOrders, products: viewProducts };

// Stands in for Polar in tests. Strict on purpose: unknown ids, wrong tokens
// and incomplete bodies are refused the way the real API does.
import http from "node:http";
import { randomUUID } from "node:crypto";

export async function fakePolar() {
  const s = {
    down: false, token: "polar_oat_good", scopes: true, org: randomUUID(), calls: [], meters: new Map(), benefits: new Map(), products: new Map(),
    links: new Map(), keys: new Map(), customers: new Map(), events: new Map(), loseAnswers: false, breakAt: null,
  };
  /** A customer goes through checkout. */
  s.buy = (name) => {
    const [link] = s.links.values(), product = s.products.get(link.products[0]);
    if (product.is_archived) throw new Error("bought an archived product");
    const benefit = product.benefits.map((b) => s.benefits.get(b)).find((b) => b.type === "license_keys");
    const customer = { id: randomUUID(), name, email: name.toLowerCase() + "@example.com" };
    const key = "WB-" + randomUUID().toUpperCase();
    s.customers.set(customer.id, customer);
    s.keys.set(key, { customer, benefit: benefit.id, status: "granted" });
    return { key, id: customer.id, product };
  };
  s.rotate = (key) => {
    const k = s.keys.get(key), next = "WB-" + randomUUID().toUpperCase();
    s.keys.delete(key);
    s.keys.set(next, k);
    return next;
  };
  /** What Polar would put on the bill. */
  s.billed = (id) => [...s.events.values()].filter((e) => e.customer_id === id).reduce((n, e) => n + e.metadata.tests, 0);

  const server = http.createServer(async (req, res) => {
    let raw = "";
    for await (const c of req) raw += c;
    const url = new URL(req.url, "http://x"), body = raw ? JSON.parse(raw) : null;
    const send = (code, out) => { res.writeHead(code, { "Content-Type": "application/json" }); res.end(JSON.stringify(out)); };
    const need = (...f) => f.every((k) => body?.[k] !== undefined);
    s.calls.push(`${req.method} ${url.pathname}`);
    if (s.down) return send(503, { detail: "down" });
    if (req.headers.authorization !== "Bearer " + s.token) return send(401, { error: "Unauthorized" });
    if (req.headers["polar-version"] !== "2026-10") return send(400, { error: "version" });
    if (s.breakAt === url.pathname) { s.breakAt = null; return send(500, { error: "boom" }); }
    if (!s.scopes && req.method === "POST") return send(403, { error: "insufficient_scope" });
    const make = (map, extra) => { const o = { id: randomUUID(), ...body, ...extra }; map.set(o.id, o); send(201, o); };
    const [, , kind, id, sub] = url.pathname.split("/");
    if (kind === "organizations") return send(200, { items: [{ id: s.org, slug: "edwin", name: "Edwin's tools" }] });
    if (kind === "meters" && need("name", "filter", "aggregation")) return make(s.meters);
    if (kind === "benefits" && need("type", "description", "properties")) {
      if (body.type === "meter_credit" && !s.meters.has(body.properties.meter_id)) return send(422, { detail: "meter" });
      return make(s.benefits);
    }
    if (kind === "products" && sub === "benefits" && s.products.has(id) && body.benefits.every((b) => s.benefits.has(b))) {
      Object.assign(s.products.get(id), { benefits: body.benefits });
      return send(200, s.products.get(id));
    }
    if (kind === "products" && req.method === "PATCH" && s.products.has(id)) return send(200, Object.assign(s.products.get(id), body));
    if (kind === "products" && need("name", "prices", "recurring_interval")) return make(s.products, { is_archived: false, benefits: [] });
    if (kind === "checkout-links") {
      if (!body.products.every((p) => s.products.has(p) && !s.products.get(p).is_archived)) return send(422, { detail: "product" });
      if (req.method === "PATCH" && s.links.has(id)) return send(200, Object.assign(s.links.get(id), body));
      if (need("payment_processor")) return make(s.links, { url: "https://buy.polar.sh/polar_cl_test" });
    }
    if (kind === "license-keys" && id === "validate" && need("key", "organization_id")) {
      const k = s.keys.get(body.key);
      if (body.organization_id !== s.org || !k || k.status !== "granted" || k.benefit !== body.benefit_id) return send(404, { error: "ResourceNotFound" });
      return send(200, { id: randomUUID(), customer_id: k.customer.id, customer: k.customer, benefit_id: k.benefit, status: "granted" });
    }
    if (kind === "events" && id === "ingest") {
      const unknown = body.events.find((e) => !s.customers.has(e.customer_id));
      if (unknown) return send(422, { detail: "customer " + unknown.customer_id });
      let inserted = 0;
      for (const e of body.events) if (!s.events.has(e.external_id)) { s.events.set(e.external_id, e); inserted++; }
      if (s.loseAnswers) return send(502, { error: "answer lost on the way back" });
      return send(200, { inserted, duplicates: body.events.length - inserted });
    }
    send(422, { detail: "not understood" });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  s.url = "http://127.0.0.1:" + server.address().port;
  s.close = () => new Promise((r) => { server.closeAllConnections(); server.close(r); });
  return s;
}

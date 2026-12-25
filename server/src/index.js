// whenbreaks service: a Cloudflare Worker with a D1 database.
//
// Polar sells the subscription, issues the key and collects the money. This
// takes scans from customers' CI, checks the key with Polar, stores the scan
// once and reports the usage back to Polar.

import { calendar } from "./calendar.js";
import * as pages from "./pages.js";
import { connect, EVENT, Polar, PolarError, setUp } from "./polar.js";

const MAX_BODY = 1_000_000;
const GRACE = 7 * 86_400_000; // how long a known key works while Polar is down
const BATCH = 40;

const SCHEMA = [
  "create table if not exists settings (k text primary key, v text not null)",
  "create table if not exists customers (org text not null, id text not null, name text not null, feed text not null unique, primary key (org, id))",
  "create table if not exists keys (hash text primary key, org text not null, customer text not null, checked integer not null)",
  `create table if not exists scans (org text not null, customer text not null, scan_id text not null, project text not null, received text not null,
     units integer not null, body text not null, sent text, attempts integer not null default 0, last_error text, primary key (org, customer, scan_id))`,
  "create index if not exists scans_unsent on scans (org, attempts, received) where sent is null",
  "create index if not exists scans_recent on scans (org, customer, received)",
];
let ready = false;

class Refuse extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

const now = () => new Date().toISOString().slice(0, 19) + "Z";
const month = () => now().slice(0, 8) + "01";
const sha = async (s) => [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)))]
  .map((b) => b.toString(16).padStart(2, "0")).join("");

const COMMON = {
  "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", // not "no-referrer": browsers then blank the Origin our admin form checks
  "Strict-Transport-Security": "max-age=31536000",
};
const json = (body, status = 200) => Response.json(body, { status, headers: COMMON });
const html = (body, status = 200, more = {}) => new Response(body, {
  status,
  headers: {
    ...COMMON, "Content-Type": "text/html; charset=utf-8", "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'", ...more,
  },
});

export default {
  async fetch(request, env, ctx) {
    try {
      return await route(request, env, ctx);
    } catch (e) {
      if (e instanceof Refuse) return json({ error: e.message }, e.status);
      console.error(e instanceof Error ? e.stack : e);
      return json({ error: "something went wrong on our side" }, 500);
    }
  },
  async scheduled(_event, env) {
    await prepare(env.DB);
    const shop = await open(env);
    if (shop) await bill(shop);
  },
};

async function route(request, env, ctx) {
  const url = new URL(request.url), at = url.pathname, get = request.method === "GET" || request.method === "HEAD";
  if (at === "/healthz") return json({ ok: true });
  await prepare(env.DB);

  if (at === "/v1/scans" && request.method === "POST") return takeScan(request, env, ctx, url.origin);
  if (at === "/v1/usage" && get) {
    const { shop, customer } = await who(request, env);
    return json(await usage(shop, customer));
  }
  if (at === "/v1/upcoming" && get) {
    const { shop, customer } = await who(request, env);
    const list = (await latest(shop.db, shop.org, customer)).flatMap(({ project, scan }) => scan.failures.map((f) => ({ ...f, project })));
    return json({ failures: list.sort((a, b) => (a.starts < b.starts ? -1 : 1)) });
  }
  const feed = get && /^\/calendar\/([A-Za-z0-9_-]{20,64})\.ics$/.exec(at);
  if (feed) {
    const c = await env.DB.prepare("select org, id from customers c where feed = ? and exists (select 1 from keys where org = c.org and customer = c.id)")
      .bind(feed[1]).first();
    if (!c) throw new Refuse(404, "not found");
    return new Response(await calendar(await latest(env.DB, c.org, c.id)), { headers: { ...COMMON, "Content-Type": "text/calendar; charset=utf-8" } });
  }
  if (at === "/calendar") {
    if (get) return html(pages.feed({}));
    if (request.method === "POST") {
      const key = String((await request.formData()).get("key") ?? "").trim();
      try {
        const { shop, customer } = await who(new Request(url, { headers: { Authorization: "Bearer " + key } }), env);
        const token = await shop.db.prepare("select feed from customers where org = ? and id = ?").bind(shop.org, customer).first("feed");
        return html(pages.feed({ address: `${url.origin}/calendar/${token}.ics` }));
      } catch (e) {
        if (e instanceof Refuse) return html(pages.feed({ error: e.status === 401 ? "That key is not active. Copy it again from your purchases page." : e.message }), e.status);
        throw e;
      }
    }
  }
  if (at === "/admin") return admin(request, env, url);
  if (get && ["/", "/welcome", "/buy"].includes(at)) {
    const shop = await open(env).catch(() => null);
    const link = shop && await shop.saved.get("url"), plan = shop && await shop.saved.get("plan");
    if (at === "/buy") {
      if (!link || !plan) throw new Refuse(503, "subscriptions are not open yet");
      return Response.redirect(link, 302);
    }
    const about = { origin: url.origin, plan: link && plan && JSON.parse(plan), portal: shop?.portal, sandbox: shop && !shop.polar.live };
    return html(at === "/" ? pages.home(about) : pages.welcome(about));
  }
  throw new Refuse(404, "not found");
}

async function prepare(db) {
  if (ready) return;
  await db.batch(SCHEMA.map((s) => db.prepare(s)));
  ready = true;
}

/** The connection to Polar and this organisation's settings, or null before setup. */
async function open(env) {
  if (!env.POLAR_TOKEN) return null;
  const db = env.DB, token = env.POLAR_TOKEN.trim(), slot = "token:" + (await sha(token)).slice(0, 32);
  let known = await db.prepare("select v from settings where k = ?").bind(slot).first("v");
  if (!known) {
    const { polar, org } = await connect(token, env.POLAR_API);
    known = JSON.stringify({ base: polar.base, org: org.id, slug: org.slug, name: org.name });
    await db.prepare("insert or replace into settings values (?, ?)").bind(slot, known).run();
  }
  const { base, org, slug, name } = JSON.parse(known), polar = new Polar(token, base);
  const saved = {
    get: (k) => db.prepare("select v from settings where k = ?").bind(org + ":" + k).first("v"),
    set: async (k, v) => { await db.prepare("insert or replace into settings values (?, ?)").bind(org + ":" + k, v).run(); },
  };
  return { db, polar, org, name, saved, portal: `https://${polar.live ? "" : "sandbox."}polar.sh/${encodeURIComponent(slug)}/portal` };
}

// ------------------------------------------------------------- customers

async function who(request, env) {
  const [, key] = /^Bearer\s+(\S{1,200})$/i.exec(request.headers.get("Authorization") ?? "") ?? [];
  if (!key) throw new Refuse(401, "send your key as: Authorization: Bearer <key>");
  const shop = await open(env).catch((e) => { throw e instanceof PolarError ? new Refuse(503, "billing is not available, try again later") : e; });
  const benefit = shop && await shop.saved.get("keys");
  if (!benefit) throw new Refuse(503, "this service is not open yet");
  const hash = await sha(shop.org + key);
  let valid;
  try {
    valid = await shop.polar.validate(key, shop.org, benefit);
  } catch (e) {
    if (!(e instanceof PolarError)) throw e;
    console.warn(e.message);
    // Polar's trouble should not break a customer's build.
    const row = await shop.db.prepare("select customer from keys where hash = ? and checked > ?").bind(hash, Date.now() - GRACE).first();
    if (!row) throw new Refuse(503, "the key could not be checked, try again later");
    return { shop, customer: row.customer };
  }
  if (!valid) {
    await shop.db.prepare("delete from keys where hash = ?").bind(hash).run();
    throw new Refuse(401, "this key is not active. Check your subscription at " + shop.portal);
  }
  const feed = btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(24)))).replace(/\+/g, "-").replace(/\//g, "_");
  await shop.db.batch([
    shop.db.prepare("insert into customers values (?, ?, ?, ?) on conflict (org, id) do update set name = excluded.name")
      .bind(shop.org, valid.customer_id, String(valid.customer?.name || valid.customer?.email || valid.customer_id).slice(0, 200), feed),
    shop.db.prepare("insert or replace into keys values (?, ?, ?, ?)").bind(hash, shop.org, valid.customer_id, Date.now()),
  ]);
  return { shop, customer: valid.customer_id };
}

const usage = async ({ db, org }, customer) => {
  const r = await db.prepare("select count(*) scans, coalesce(sum(units), 0) units from scans where org = ? and customer = ? and received >= ?")
    .bind(org, customer, month()).first();
  return { month: month().slice(0, 7), scans: r.scans, units: r.units };
};

/** The most recent scan of each project. */
async function latest(db, org, customer) {
  const { results } = await db.prepare(`select project, body from (select project, body, row_number() over (partition by project order by received desc, rowid desc) n
    from scans where org = ? and customer = ?) where n = 1 order by project limit 200`).bind(org, customer).all();
  return results.map((r) => ({ project: r.project, scan: JSON.parse(r.body) }));
}

// ----------------------------------------------------------------- scans

async function takeScan(request, env, ctx, origin) {
  if (!request.headers.get("Authorization")) throw new Refuse(401, "send your key as: Authorization: Bearer <key>");
  if (Number(request.headers.get("Content-Length") ?? 0) > MAX_BODY) throw new Refuse(413, `a scan can be at most ${MAX_BODY} bytes`);
  const raw = await request.arrayBuffer();
  if (raw.byteLength > MAX_BODY) throw new Refuse(413, `a scan can be at most ${MAX_BODY} bytes`);
  let scan;
  try {
    scan = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
  } catch {
    throw new Refuse(400, "not valid JSON");
  }
  scan = checked(scan);
  const { shop, customer } = await who(request, env);
  // One statement, so two copies of a scan arriving together still count once.
  const { meta } = await shop.db.prepare("insert or ignore into scans (org, customer, scan_id, project, received, units, body, sent) values (?, ?, ?, ?, ?, ?, ?, ?)")
    .bind(shop.org, customer, scan.scan_id, scan.project, now(), scan.read_clock, JSON.stringify(scan), scan.read_clock ? null : "nothing to bill").run();
  if (meta.changes) ctx.waitUntil(bill(shop));
  const feed = await shop.db.prepare("select feed from customers where org = ? and id = ?").bind(shop.org, customer).first("feed");
  return json({ metered: meta.changes ? scan.read_clock : 0, month_total: (await usage(shop, customer)).units, calendar: `${origin}/calendar/${feed}.ics` });
}

const WHEN = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/;
const moment = (s) => typeof s === "string" && WHEN.test(s) && !Number.isNaN(Date.parse(s));
const text = (s, max) => typeof s === "string" && s.length > 0 && s.length <= max;

/** Keeps only the fields we know, in the shape we expect. */
function checked(scan) {
  if (!scan || typeof scan !== "object" || Array.isArray(scan)) throw new Refuse(400, "expected a JSON object");
  if (!text(scan.scan_id, 64)) throw new Refuse(400, "scan_id must be text of 1 to 64 characters");
  if (!text(scan.project, 200)) throw new Refuse(400, "project must be text of 1 to 200 characters");
  if (!Number.isInteger(scan.read_clock) || scan.read_clock < 0 || scan.read_clock > 1_000_000) throw new Refuse(400, "read_clock must be a whole number");
  if (!moment(scan.scanned_at)) throw new Refuse(400, "scanned_at must look like 2026-12-25T09:00:00Z");
  if (!Array.isArray(scan.failures) || scan.failures.length > 5000) throw new Refuse(400, "failures must be a list");
  const failures = scan.failures.map((f) => {
    if (!moment(f?.starts) || typeof f.test !== "string" || typeof f.pattern !== "string") throw new Refuse(400, "a failure entry is malformed");
    return {
      starts: f.starts, test: f.test.slice(0, 500), pattern: f.pattern.slice(0, 200), precision: String(f.precision ?? "exact").slice(0, 60),
      cause: f.cause ? { site: String(f.cause.site).slice(0, 300), text: String(f.cause.text).slice(0, 200) } : null,
    };
  });
  return { scan_id: scan.scan_id, project: scan.project, scanned_at: scan.scanned_at, read_clock: scan.read_clock, failures };
}

/**
 * Reports usage that has not reached Polar yet. Safe to repeat: every event
 * carries its scan as external_id, and Polar ignores the ones it has seen.
 */
async function bill({ db, polar, org }) {
  const { results } = await db.prepare("select rowid, customer, scan_id, units, received from scans where org = ? and sent is null order by attempts, received limit ?")
    .bind(org, BATCH).all();
  if (!results.length) return;
  const event = (r) => ({ name: EVENT, customer_id: r.customer, external_id: `${r.customer}:${r.scan_id}`, timestamp: r.received, metadata: { tests: r.units } });
  const done = (rows) => db.batch(rows.map((r) => db.prepare("update scans set sent = ?, last_error = null where rowid = ?").bind(now(), r.rowid)));
  const failed = (rows, e) => db.batch(rows.map((r) => db.prepare("update scans set attempts = attempts + 1, last_error = ? where rowid = ?").bind(String(e.message).slice(0, 300), r.rowid)));
  try {
    await polar.ingest(results.map(event));
    await done(results);
  } catch (e) {
    if (!(e instanceof PolarError)) throw e;
    console.warn(e.message);
    if (results.length === 1 || ![400, 404, 422].includes(e.status)) return void await failed(results, e);
    // One bad entry must not hold up everyone else's.
    const good = [], bad = [];
    for (const r of results) {
      try {
        await polar.ingest([event(r)]);
        good.push(r);
      } catch (e) {
        if (!(e instanceof PolarError)) throw e;
        bad.push([r, e]);
      }
    }
    if (good.length) await done(good);
    for (const [r, e] of bad) await failed([r], e);
  }
}

// ----------------------------------------------------------------- admin

async function admin(request, env, url) {
  const password = env.ADMIN_PASSWORD ?? "";
  if (password.length < 12) return html(pages.admin({ error: "Set ADMIN_PASSWORD to at least 12 characters in Cloudflare, under Settings, Variables and Secrets." }), 503);
  let given = "";
  try {
    given = new TextDecoder().decode(Uint8Array.from(atob((request.headers.get("Authorization") ?? "").replace(/^Basic\s+/i, "")), (c) => c.charCodeAt(0)));
  } catch { /* not base64: treated as no password */ }
  if (await sha("admin" + given.slice(given.indexOf(":") + 1)) !== await sha("admin" + password) || !given.includes(":"))
    return html("Password needed. Leave the user name empty or type anything.", 401, { "WWW-Authenticate": 'Basic realm="whenbreaks", charset="UTF-8"' });

  let shop = null, error = "";
  try {
    shop = await open(env);
    if (!shop) error = "Add POLAR_TOKEN in Cloudflare, under Settings, Variables and Secrets.";
    if (shop && request.method === "POST") {
      if (request.headers.get("Origin") !== url.origin) throw new Refuse(403, "open this page directly and try again");
      await setUp(shop.polar, planFrom(await request.formData()), url.origin, shop.saved);
      return new Response(null, { status: 303, headers: { ...COMMON, Location: "/admin" } });
    }
  } catch (e) {
    if (!(e instanceof PolarError) && !(e instanceof Refuse)) throw e;
    error = e instanceof Refuse ? e.message : explain(e);
  }
  if (!shop) return html(pages.admin({ error }), 200);
  const [plan, link, customers, waiting] = await Promise.all([
    shop.saved.get("plan"), shop.saved.get("url"),
    shop.db.prepare(`select c.name, count(s.scan_id) scans, coalesce(sum(s.units), 0) units from customers c left join scans s
      on s.org = c.org and s.customer = c.id and s.received >= ? where c.org = ? group by c.id order by units desc limit 200`).bind(month(), shop.org).all(),
    shop.db.prepare("select count(*) n, max(last_error) error from scans where org = ? and sent is null").bind(shop.org).first(),
  ]);
  return html(pages.admin({
    org: shop.org, status: `Connected to ${shop.name} on Polar.`, sandbox: !shop.polar.live, error, origin: url.origin,
    plan: plan && JSON.parse(plan), url: link, customers: customers.results, waiting,
  }), error ? 400 : 200);
}

function planFrom(form) {
  const read = (name, min, max, whole) => {
    const raw = String(form.get(name) ?? "").trim(), n = Number(raw);
    if (raw === "" || !Number.isFinite(n) || n < min || n > max || (whole && !Number.isInteger(n))) throw new Refuse(400, `"${name}" must be a number from ${min} to ${max}.`);
    return whole ? n : Math.round(n * 100) / 100;
  };
  return { price: read("price", 1, 10_000), included: read("included", 0, 100_000_000, true), extra: read("extra", 0, 1000), trial: read("trial", 0, 90, true) };
}

function explain(e) {
  if (e.status === 401) return "Polar does not accept this token. Create a new one and replace POLAR_TOKEN in Cloudflare.";
  if (e.status === 403) return "The token is missing a permission. In Polar, open Settings, Access Tokens and tick read and write for benefits, checkout_links, events, license_keys, meters, organizations and products. " + e.message;
  if (!e.status) return "Polar could not be reached. Nothing is lost, try again in a minute.";
  return e.message;
}

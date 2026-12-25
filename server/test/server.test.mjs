import assert from "node:assert/strict";
import path from "node:path";
import { after, before, beforeEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { convertV4MiniflareOptions, Miniflare } from "miniflare";
import { fakePolar } from "./fake-polar.mjs";

const SRC = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "src");
const PASS = "correct horse battery";
const HOME = "https://wb.example";
let polar, mf;

async function boot(bindings = {}) {
  await mf?.dispose();
  mf = new Miniflare(convertV4MiniflareOptions({
    modulesRoot: SRC, modules: ["index.js", "polar.js", "pages.js", "calendar.js"].map((f) => ({ type: "ESModule", path: path.join(SRC, f) })),
    compatibilityDate: "2026-10-01", d1Databases: ["DB"],
    bindings: { POLAR_TOKEN: polar.token, ADMIN_PASSWORD: PASS, POLAR_API: polar.url, ...bindings },
  }));
}
before(async () => { polar = await fakePolar(); });
beforeEach(async () => { await polar.close(); polar = await fakePolar(); await boot(); });
after(async () => { await mf?.dispose(); await polar.close(); });

const call = (p, init = {}) => mf.dispatchFetch(HOME + p, { redirect: "manual", ...init });
const basic = (pw = PASS) => "Basic " + Buffer.from("me:" + pw).toString("base64");
const setPrice = (plan = {}, headers = {}) => call("/admin", {
  method: "POST", body: new URLSearchParams({ price: 19, included: 10000, extra: 2, trial: 14, ...plan }).toString(),
  headers: { Authorization: basic(), Origin: HOME, "Content-Type": "application/x-www-form-urlencoded", ...headers },
});
const SCAN = {
  scan_id: "s1", project: "acme/shop", scanned_at: "2026-12-25T09:00:00Z", read_clock: 40, failures: [
    { starts: "2027-03-01T00:00:00Z", test: "t.py::test_coupon", pattern: "from then on", precision: "exact", confirmed: true, cause: { site: "shop.py:5", text: "now < 2027-03-01" } }],
};
const upload = async (key, scan = {}) => {
  const r = await call("/v1/scans", { method: "POST", body: typeof scan === "string" ? scan : JSON.stringify({ ...SCAN, ...scan }), headers: key ? { Authorization: "Bearer " + key } : {} });
  return { status: r.status, ...(await r.json()) };
};
const settle = async (ok) => { for (let i = 0; i < 100 && !ok(); i++) await new Promise((r) => setTimeout(r, 20)); assert.ok(ok()); };
const hourly = async () => (await mf.getWorker()).scheduled({ cron: "23 * * * *" });

test("from setting a price to being paid, with no manual step", async () => {
  assert.match(await (await call("/")).text(), /open soon/);
  assert.equal((await setPrice()).status, 303);
  const shopfront = await (await call("/")).text();
  assert.match(shopfront, /\$19 a month, 10,000 tests included, then \$2 per 1,000 tests/);
  assert.equal((await call("/buy")).headers.get("location"), "https://buy.polar.sh/polar_cl_test");

  const { key, id, product } = polar.buy("Acme");
  assert.deepEqual(product.prices.map((p) => p.price_amount ?? p.unit_amount), [1900, "0.2"]);
  assert.equal(product.trial_interval_count, 14);
  assert.equal(product.benefits.length, 2);
  const [meter] = polar.meters.values();
  assert.deepEqual(meter.filter.clauses[0], { property: "name", operator: "eq", value: "clock_tests_scanned" });

  const r = await upload(key);
  assert.deepEqual([r.status, r.metered, r.month_total], [200, 40, 40]);
  await settle(() => polar.billed(id) === 40);
  const panel = await (await call("/admin", { headers: { Authorization: basic() } })).text();
  assert.match(panel, /Acme/);
  assert.match(panel, /All usage has reached Polar/);
});

test("the same scan counts once, even when copies arrive together", async () => {
  await setPrice();
  const { key, id } = polar.buy("Acme");
  const all = await Promise.all(Array.from({ length: 10 }, () => upload(key)));
  assert.deepEqual(all.map((r) => r.metered).sort((a, b) => a - b), [0, 0, 0, 0, 0, 0, 0, 0, 0, 40]);
  assert.equal((await upload(key, { scan_id: "s2", read_clock: 2 })).month_total, 42);
  await settle(() => polar.billed(id) === 42);
});

test("a customer can replace a lost key; the old one stops", async () => {
  await setPrice();
  const { key, id } = polar.buy("Acme");
  const first = await upload(key);
  const next = polar.rotate(key);
  assert.equal((await upload(key, { scan_id: "s2" })).status, 401);
  const r = await upload(next, { scan_id: "s3" });
  assert.deepEqual([r.metered, r.month_total, r.calendar], [40, 80, first.calendar]);
  await settle(() => polar.billed(id) === 80);
});

test("cancelling ends access, including the calendar", async () => {
  await setPrice();
  const { key } = polar.buy("Acme");
  const { calendar } = await upload(key);
  assert.equal((await call(new URL(calendar).pathname)).status, 200);
  polar.keys.get(key).status = "revoked";
  const r = await upload(key, { scan_id: "s2" });
  assert.equal(r.status, 401);
  assert.match(r.error, /polar\.sh\/edwin\/portal/);
  assert.equal((await call(new URL(calendar).pathname)).status, 404);
});

test("when Polar is down, known customers keep working and are billed later", async () => {
  await setPrice();
  const { key, id } = polar.buy("Acme"), other = polar.buy("New");
  await upload(key);
  await settle(() => polar.billed(id) === 40);
  polar.down = true;
  assert.equal((await upload(key, { scan_id: "s2" })).metered, 40);
  assert.equal((await upload(other.key)).status, 503);
  await hourly();
  assert.equal(polar.billed(id), 40);
  assert.match(await (await call("/admin", { headers: { Authorization: basic() } })).text(), /1 scans are waiting/);
  polar.down = false;
  await hourly();
  assert.equal(polar.billed(id), 80);
});

test("an answer lost on the way back does not charge twice", async () => {
  await setPrice();
  const { key, id } = polar.buy("Acme");
  polar.loseAnswers = true;
  await upload(key);
  await settle(() => polar.billed(id) === 40);
  await hourly();
  polar.loseAnswers = false;
  await hourly();
  await hourly();
  assert.equal(polar.billed(id), 40);
  assert.match(await (await call("/admin", { headers: { Authorization: basic() } })).text(), /All usage has reached Polar/);
});

test("one customer Polar refuses does not hold up the others", async () => {
  await setPrice();
  const gone = polar.buy("Gone"), fine = polar.buy("Fine");
  polar.down = false;
  polar.loseAnswers = true; // keep both waiting
  await upload(gone.key);
  await upload(fine.key);
  polar.loseAnswers = false;
  polar.events.clear();
  polar.customers.delete(gone.id);
  await hourly();
  assert.equal(polar.billed(fine.id), 40);
});

test("customers cannot see each other", async () => {
  await setPrice();
  const a = polar.buy("A"), b = polar.buy("B");
  await upload(a.key);
  const see = async (key, p) => (await call(p, { headers: { Authorization: "Bearer " + key } })).json();
  assert.equal((await see(a.key, "/v1/upcoming")).failures.length, 1);
  assert.deepEqual((await see(b.key, "/v1/upcoming")).failures, []);
  assert.equal((await see(b.key, "/v1/usage")).units, 0);
  assert.equal((await call("/calendar/" + "x".repeat(32) + ".ics")).status, 404);
});

test("the calendar follows the latest scan of each project", async () => {
  await setPrice();
  const { key } = polar.buy("Acme");
  await upload(key);
  const { calendar } = await upload(key, { scan_id: "s2", project: "acme/über,x" });
  const read = async () => (await call(new URL(calendar).pathname)).text();
  let ics = await read();
  assert.equal(ics.match(/BEGIN:VEVENT/g).length, 2);
  assert.match(ics, /DTSTART:20270301T000000Z\r\n/);
  assert.match(ics, /acme\/über\\,x/);
  assert.ok(ics.split("\r\n").every((l) => Buffer.byteLength(l) <= 75));
  await upload(key, { scan_id: "s3", failures: [] });
  ics = await read();
  assert.equal(ics.match(/BEGIN:VEVENT/g).length, 1);
});

test("a customer can look up the calendar with the key alone", async () => {
  await setPrice();
  const { key } = polar.buy("Acme");
  const ask = (k) => call("/calendar", { method: "POST", body: new URLSearchParams({ key: k }).toString(), headers: { "Content-Type": "application/x-www-form-urlencoded" } });
  const shown = await (await ask(" " + key + " ")).text();
  assert.equal((await call(/calendar\/[\w-]+\.ics/.exec(shown)[0].replace(/^/, "/"))).status, 200);
  assert.ok(!shown.includes(key));
  assert.equal((await ask("nope")).status, 401);
  assert.equal((await ask("")).status, 401);
});

test("a new price keeps the buy link and leaves current customers alone", async () => {
  await setPrice();
  const first = polar.buy("Early");
  assert.equal((await setPrice({ price: 29, included: 0, trial: 0 })).status, 303);
  assert.equal(polar.links.size, 1);
  assert.equal(polar.meters.size, 1);
  const second = polar.buy("Late");
  assert.equal(second.product.prices[0].price_amount, 2900);
  assert.equal(first.product.is_archived, true);
  assert.equal((await upload(first.key)).status, 200);
  assert.equal((await upload(second.key)).status, 200);
  assert.equal((await setPrice()).status, 303); // back to the first price: reused, not duplicated
  assert.equal(polar.products.size, 2);
  assert.equal(polar.buy("Third").product.id, first.product.id);
  assert.equal((await setPrice({ extra: 0 })).status, 303);
  assert.equal(polar.buy("Flat").product.prices.length, 1);
  assert.match(await (await call("/")).text(), /for any number of tests/);
});

test("setup that breaks halfway continues where it stopped", async () => {
  polar.breakAt = "/v1/products/";
  const r = await setPrice();
  assert.equal(r.status, 400);
  assert.match(await r.text(), /did not work/);
  assert.equal((await setPrice()).status, 303);
  assert.deepEqual([polar.meters.size, polar.benefits.size, polar.products.size, polar.links.size], [1, 2, 1, 1]);
});

test("the admin page is locked", async () => {
  assert.equal((await call("/admin")).status, 401);
  for (const bad of [basic("wrong"), basic(""), "Basic %%%", "Basic " + Buffer.from(PASS).toString("base64")])
    assert.equal((await call("/admin", { headers: { Authorization: bad } })).status, 401);
  assert.equal((await setPrice({}, { Origin: "https://evil.example" })).status, 400);
  assert.equal(polar.products.size, 0);
  await boot({ ADMIN_PASSWORD: "short" });
  assert.equal((await call("/admin", { headers: { Authorization: basic("short") } })).status, 503);
});

test("problems with the token are explained in plain words", async () => {
  const see = async () => (await call("/admin", { headers: { Authorization: basic() } })).text();
  await boot({ POLAR_TOKEN: "polar_oat_bad" });
  assert.match(await see(), /does not accept this token/);
  await boot({ POLAR_TOKEN: "" });
  assert.match(await see(), /Add POLAR_TOKEN/);
  await boot();
  polar.scopes = false;
  assert.match(await (await setPrice()).text(), /missing a permission/);
  assert.equal((await setPrice({ price: "abc" })).status, 400);
  assert.equal((await setPrice({ price: "-5" })).status, 400);
});

test("bad uploads are refused and never billed", async () => {
  await setPrice();
  const { key, id } = polar.buy("Acme");
  assert.equal((await upload(null)).status, 401);
  assert.equal((await upload("WB-GUESS")).status, 401);
  for (const bad of ["{", "[]", "null", { read_clock: -1 }, { read_clock: true }, { read_clock: "9" }, { read_clock: 1.5 }, { scan_id: "" }, { project: 5 },
    { failures: [{}] }, { failures: [null] }, { failures: "x" }, { scanned_at: "yesterday" }, { failures: [{ ...SCAN.failures[0], starts: "2027-13-45T00:00:00Z" }] }])
    assert.equal((await upload(key, bad)).status, 400, JSON.stringify(bad));
  assert.equal((await upload(key, JSON.stringify({ ...SCAN, project: "x".repeat(1_100_000) }))).status, 413);
  assert.equal((await upload(key, { read_clock: 0 })).metered, 0);
  await hourly();
  assert.equal(polar.billed(id), 0);
});

test("names from outside cannot inject markup", async () => {
  await setPrice();
  const { key } = polar.buy("<script>alert(1)</script>");
  await upload(key);
  const r = await call("/admin", { headers: { Authorization: basic() } });
  const body = await r.text();
  assert.ok(!body.includes("<script>"));
  assert.match(r.headers.get("content-security-policy"), /default-src 'none'/);
});

test("keys are stored only as hashes", async () => {
  await setPrice();
  const { key } = polar.buy("Acme");
  await upload(key);
  const db = await mf.getD1Database("DB");
  for (const t of ["settings", "customers", "keys", "scans"]) assert.ok(!JSON.stringify((await db.prepare("select * from " + t).all()).results).includes(key));
  assert.ok(!JSON.stringify((await db.prepare("select * from settings").all()).results).includes(polar.token));
});

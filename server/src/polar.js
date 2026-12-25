// Everything that talks to Polar, which takes the payments. The request bodies
// are type-checked against Polar's own SDK definitions ("npm test").

/** @typedef {import("@polar-sh/sdk/2026-10").models.MeterCreate} MeterCreate */
/** @typedef {import("@polar-sh/sdk/2026-10").models.BenefitLicenseKeysCreate} KeyBenefit */
/** @typedef {import("@polar-sh/sdk/2026-10").models.BenefitMeterCreditCreate} CreditBenefit */
/** @typedef {import("@polar-sh/sdk/2026-10").models.ProductCreateRecurring} ProductCreate */
/** @typedef {import("@polar-sh/sdk/2026-10").models.CheckoutLinkCreateProducts} LinkCreate */
/** @typedef {import("@polar-sh/sdk/2026-10").models.EventCreateCustomer} EventCreate */
/** @typedef {import("@polar-sh/sdk/2026-10").models.EventsIngest} EventsIngest */
/** @typedef {import("@polar-sh/sdk/2026-10").models.EventsIngestResponse} IngestResult */
/** @typedef {import("@polar-sh/sdk/2026-10").models.LicenseKeyValidate} KeyValidate */
/** @typedef {import("@polar-sh/sdk/2026-10").models.ValidatedLicenseKey} ValidatedKey */
/** @typedef {{ price: number, included: number, extra: number, trial: number }} Plan */

const LIVE = "https://api.polar.sh";
const SANDBOX = "https://sandbox-api.polar.sh";
export const EVENT = "clock_tests_scanned";

export class PolarError extends Error {
  /** @param {number} status @param {string} message */
  constructor(status, message) {
    super(message);
    this.status = status; // 0 when Polar could not be reached
  }
}

export class Polar {
  /** @param {string} token @param {string} base */
  constructor(token, base) {
    this.token = token;
    this.base = base;
  }

  get live() {
    return this.base !== SANDBOX;
  }

  /** @param {string} method @param {string} path @param {unknown} [body] @returns {Promise<any>} */
  async call(method, path, body) {
    let res;
    try {
      res = await fetch(this.base + path, {
        method,
        headers: {
          Authorization: "Bearer " + this.token, "Content-Type": "application/json", "Polar-Version": "2026-10",
          "User-Agent": "whenbreaks",
        },
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(15000),
        redirect: "manual",
      });
    } catch (e) {
      throw new PolarError(0, "Polar could not be reached: " + (e instanceof Error ? e.message : e));
    }
    const text = await res.text();
    if (!res.ok) throw new PolarError(res.status, `Polar said ${res.status} to ${method} ${path}: ${text.slice(0, 400)}`);
    try {
      return text ? JSON.parse(text) : null;
    } catch {
      throw new PolarError(0, "Polar sent an answer that is not JSON");
    }
  }

  /** The organisation the token belongs to. */
  async organization() {
    const page = await this.call("GET", "/v1/organizations/?limit=2");
    if (!page.items?.length) throw new PolarError(403, "this token does not belong to an organisation");
    return page.items[0];
  }

  /** @param {string} key @param {string} organization_id @param {string} benefit_id @returns {Promise<ValidatedKey | null>} */
  async validate(key, organization_id, benefit_id) {
    /** @type {KeyValidate} */
    const body = { key, organization_id, benefit_id };
    try {
      return await this.call("POST", "/v1/license-keys/validate", body);
    } catch (e) {
      // 404: unknown, revoked, disabled or expired. 422: not even shaped like a key.
      if (e instanceof PolarError && (e.status === 404 || e.status === 422)) return null;
      throw e;
    }
  }

  /** @param {EventCreate[]} events */
  async ingest(events) {
    /** @type {EventsIngest} */
    const body = { events };
    /** @type {IngestResult} */
    const out = await this.call("POST", "/v1/events/ingest", body);
    const taken = out.inserted + (out.duplicates ?? 0);
    if (taken !== events.length) throw new PolarError(0, `Polar took ${taken} of ${events.length} events`);
  }
}

/** Works out from the token alone whether it is for the sandbox. @param {string} token @param {string} [override] */
export async function connect(token, override) {
  const bases = override ? [override] : [LIVE, SANDBOX];
  let last;
  for (const base of bases) {
    const polar = new Polar(token, base);
    try {
      return { polar, org: await polar.organization() };
    } catch (e) {
      last = e;
      if (!(e instanceof PolarError) || e.status !== 401) throw e;
    }
  }
  throw last;
}

/** @param {number} n cents, without floating point noise */
const cents = (n) => n.toFixed(6).replace(/\.?0+$/, "");

/** @param {Plan} plan */
export const planId = (plan) => [plan.price, plan.included, plan.extra, plan.trial].join("/");

/**
 * Creates whatever is missing in Polar and returns the checkout address.
 * Each finished step is saved, so an interrupted setup continues where it was.
 *
 * @param {Polar} polar
 * @param {Plan} plan
 * @param {string} origin
 * @param {{ get(k: string): Promise<string | null>, set(k: string, v: string): Promise<void> }} saved
 */
export async function setUp(polar, plan, origin, saved) {
  /** @param {string} name @param {() => Promise<string>} make */
  const once = async (name, make) => {
    const have = await saved.get(name);
    if (have) return have;
    const id = await make();
    await saved.set(name, id);
    return id;
  };

  const meter = await once("meter", async () => {
    /** @type {MeterCreate} */
    const body = {
      name: "Clock tests scanned",
      filter: { conjunction: "and", clauses: [{ property: "name", operator: "eq", value: EVENT }] },
      aggregation: { func: "sum", property: "tests" },
    };
    return (await polar.call("POST", "/v1/meters/", body)).id;
  });
  const keys = await once("keys", async () => {
    /** @type {KeyBenefit} */
    const body = { type: "license_keys", description: "whenbreaks API key", properties: { prefix: "WB" } };
    return (await polar.call("POST", "/v1/benefits/", body)).id;
  });

  const id = planId(plan);
  const credit = plan.included && plan.extra && await once("credit:" + plan.included, async () => {
    /** @type {CreditBenefit} */
    const body = {
      type: "meter_credit", description: plan.included.toLocaleString("en-US") + " tests a month",
      properties: { units: plan.included, rollover: false, meter_id: meter },
    };
    return (await polar.call("POST", "/v1/benefits/", body)).id;
  });
  const product = await once("product:" + id, async () => {
    /** @type {ProductCreate} */
    const body = {
      name: "whenbreaks for business",
      description: "Commercial licence for whenbreaks, billed by use. One unit is one test that reads the clock, once per scan.",
      recurring_interval: "month",
      prices: [
        { amount_type: "fixed", price_currency: "usd", price_amount: Math.round(plan.price * 100) },
        // dollars per 1,000 tests to cents per test
        ...(plan.extra ? [/** @type {const} */ ({ amount_type: "metered_unit", price_currency: "usd", meter_id: meter, unit_amount: cents(plan.extra / 10) })] : []),
      ],
      ...(plan.trial ? { trial_interval: "day", trial_interval_count: plan.trial } : {}),
    };
    return (await polar.call("POST", "/v1/products/", body)).id;
  });
  const before = await saved.get("product");
  if (before && before !== product) await polar.call("PATCH", "/v1/products/" + product, { is_archived: false });
  await polar.call("POST", `/v1/products/${product}/benefits`, { benefits: credit ? [keys, credit] : [keys] });

  /** @type {LinkCreate} */
  const link = { payment_processor: "stripe", products: [product], success_url: origin + "/welcome", label: "whenbreaks", allow_discount_codes: true };
  const existing = await saved.get("link");
  if (existing) {
    // A new price keeps the same buy link. People already subscribed keep theirs.
    const { payment_processor: _, ...patch } = link;
    await polar.call("PATCH", "/v1/checkout-links/" + existing, patch);
  } else {
    const made = await polar.call("POST", "/v1/checkout-links/", link);
    await saved.set("url", made.url);
    await saved.set("link", made.id);
  }
  if (before && before !== product) await polar.call("PATCH", "/v1/products/" + before, { is_archived: true });
  await saved.set("product", product);
  await saved.set("plan", JSON.stringify(plan));
  return saved.get("url");
}

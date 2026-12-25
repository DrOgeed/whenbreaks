// The pages people see. Everything that comes from outside goes through e().

/** @param {unknown} s */
const e = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
/** @param {number} n */
const num = (n) => Number(n).toLocaleString("en-US");
/** @param {number} n */
const usd = (n) => "$" + (Number.isInteger(n) ? n : n.toFixed(2));

const CSS = `
:root{--bg:#fbfaf7;--ink:#1d1f1c;--dim:#62665e;--line:#dcdad2;--mark:#b3261e;--card:#fff;--go:#1d1f1c;--on:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#161814;--ink:#ecebe4;--dim:#a2a69b;--line:#34372f;--mark:#ff8a7a;--card:#1e211b;--go:#ecebe4;--on:#161814}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.55 system-ui,sans-serif}
main{max-width:640px;margin:0 auto;padding:40px 20px 64px}h1{font-size:31px;line-height:1.2;letter-spacing:-.02em;margin:0 0 14px;text-wrap:balance}
h2{font-size:19px;margin:36px 0 8px}p{margin:0 0 14px}.dim{color:var(--dim)}a{color:inherit}
code,pre{font:14px/1.5 ui-monospace,Menlo,Consolas,monospace}pre{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px;overflow-x:auto}
.btn,button{display:inline-block;background:var(--go);color:var(--on);border:0;border-radius:8px;padding:13px 20px;font:600 17px system-ui,sans-serif;text-decoration:none;cursor:pointer}
.box{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin:0 0 14px}.bad{border-color:var(--mark)}
label{display:block;margin:0 0 14px}label span{display:block;font-weight:600}label small{display:block;color:var(--dim);margin-bottom:5px}
input{width:100%;font:17px system-ui,sans-serif;padding:11px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink)}
a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid var(--mark);outline-offset:2px}
form .dim{margin-top:12px}.scroll{overflow-x:auto;margin-bottom:12px}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:9px 12px 9px 0;border-bottom:1px solid var(--line)}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
ol{padding-left:22px}li{margin-bottom:14px}.wrap{overflow-wrap:anywhere}`;

const page = (title, body) => `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${e(title)}</title><style>${CSS}</style></head><body><main>${body}</main></body></html>`;

/** @param {import("./polar.js").Plan} plan */
export function price(plan) {
  if (!plan.extra) return `${usd(plan.price)} a month for any number of tests`;
  return `${usd(plan.price)} a month` + (plan.included ? `, ${num(plan.included)} tests included, then ` : ", plus ") + `${usd(plan.extra)} per 1,000 tests`;
}

const REPO = "https://github.com/DrOgeed/whenbreaks";

export const home = ({ plan, portal, sandbox }) => page("whenbreaks for business", `
<h1>Know the exact date your tests will start failing</h1>
<p>whenbreaks scans a pytest suite and names the day each test will break: an expired fixture, a certificate, a leap year. It shows the line responsible, and it reproduces every failure before reporting it.</p>
<p><a href="${REPO}#does-it-work">See how it did on aiohttp, aioquic and python-dateutil</a></p>
${sandbox ? '<div class="box">Test mode. No real payments are taken.</div>' : ""}
${plan ? `<h2>For business use</h2>
<p><strong>${e(price(plan))}.</strong>${plan.trial ? ` Free for the first ${e(plan.trial)} days.` : ""} A test counts once per scan, and only if it reads the clock. Repeating a CI run is free.</p>
<p><a class="btn" href="/buy">${plan.trial ? "Start the free trial" : "Subscribe"}</a></p>
<p class="dim">Your key arrives as soon as you subscribe. Cancel whenever you like.</p>` : "<p>Subscriptions open soon.</p>"}
<h2>Already a customer</h2><p>${portal ? `<a href="${e(portal)}">Find or replace your key, see invoices, or cancel</a>. <a href="/calendar">Get your calendar of upcoming failures</a>.` : "The customer area opens soon."}</p>
<p class="dim">Personal, research, educational and other noncommercial use is free. <a href="${REPO}">Get it on GitHub</a>.</p>`);

export const welcome = ({ origin, portal }) => page("Set up whenbreaks", `
<h1>You're in. Three steps left.</h1>
<ol>
<li><strong>Copy your key</strong> from ${portal ? `<a href="${e(portal)}">your purchases page</a>` : "your purchases page"}. Sign in with the email address you paid with.</li>
<li><strong>Save it in GitHub.</strong> In your repository open Settings, Secrets and variables, Actions, then New repository secret. Name it <code>WHENBREAKS_KEY</code>.</li>
<li><strong>Add this file</strong> as <code>.github/workflows/whenbreaks.yml</code>. Change the install line to whatever your project needs.
<pre>${e(`name: whenbreaks
on:
  workflow_dispatch:
  schedule: [{ cron: "17 5 * * 1" }]
permissions: { contents: read }
jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
      - uses: actions/setup-python@v6
        with: { python-version: "3.13" }
      - run: pip install -e . pytest
      - uses: DrOgeed/whenbreaks@main
        with:
          key: \${{ secrets.WHENBREAKS_KEY }}
          url: ${origin}`)}</pre></li>
</ol>
<p>Then run it from the Actions tab. It repeats every Monday, and the job fails when a test is within 90 days of breaking.</p>
<p><a href="/calendar">Get your private calendar</a> to be reminded 30 days before anything breaks.</p>`);

export const feed = ({ address, error }) => page("Your calendar", address ? `
<h1>Your private calendar</h1>
<p>Add this address in Google Calendar (Other calendars, From URL), Outlook or Apple Calendar. It updates after every scan.</p>
<pre>${e(address)}</pre>
<p><a class="btn" href="${e(address.replace(/^https?:/, "webcal:"))}">Open in my calendar app</a></p>
<p class="dim">Anyone with this address can see your test names and dates, so share it only with your team.</p>` : `
<h1>Get your private calendar</h1>
<p>Every date on which one of your tests will start failing, with a reminder 30 days before.</p>
${error ? `<div class="box bad wrap" role="alert">${e(error)}</div>` : ""}
<form method="post" action="/calendar"><label><span>Your key</span><input name="key" type="password" autocomplete="off" required maxlength="200"></label><button>Show my calendar</button></form>`);

export const admin = ({ status, plan, url, origin, customers, waiting, error, sandbox, org }) => page("whenbreaks admin", `
<h1>${plan ? "Your shop is open" : "Set your price"}</h1>
${error ? `<div class="box bad wrap" role="alert"><strong>That did not work.</strong> ${e(error)}</div>` : ""}
${status ? `<p class="dim">${e(status)}</p>` : ""}
${sandbox ? `<div class="box"><strong>Test mode.</strong> This is a Polar sandbox token, so no real money moves. Pay with card 4242 4242 4242 4242 to try it. To go live, replace <code>POLAR_TOKEN</code> with one from polar.sh and save your price again.</div>` : ""}
${plan ? `<h2>Send customers here</h2><p class="wrap"><a href="${e(origin)}">${e(origin)}</a></p><p class="dim wrap">They pay, get their key and set it up without you. Direct checkout: <a href="${e(url)}">${e(url)}</a></p>
<h2>This month</h2>
${customers.length ? `<div class="scroll"><table><tr><th>Customer</th><th class="n">Scans</th><th class="n">Tests</th></tr>${customers.map((c) =>
    `<tr><td class="wrap">${e(c.name)}</td><td class="n">${num(c.scans)}</td><td class="n">${num(c.units)}</td></tr>`).join("")}</table></div>` : "<p>No scans yet.</p>"}
<p class="dim">${waiting.n ? `${num(waiting.n)} scans are waiting to be billed and will be retried within the hour.${waiting.error ? " Last problem: " + e(waiting.error) : ""}` : "All usage has reached Polar."} Payments, refunds and payouts are in Polar.</p>` : ""}
${org ? `<h2>${plan ? "Change the price" : "Price"}</h2>
<form method="post" action="/admin">
<label><span>Monthly price, US dollars</span><small>Polar keeps 5% plus 50 cents of each payment, a little more on foreign cards.</small><input name="price" type="number" inputmode="decimal" min="1" max="10000" step="0.01" required value="${e(plan?.price ?? 19)}"></label>
<label><span>Tests included each month</span><small>200 date-dependent tests scanned every working day come to about 4,400.</small><input name="included" type="number" inputmode="numeric" min="0" max="100000000" step="1" required value="${e(plan?.included ?? 10000)}"></label>
<label><span>Each further 1,000 tests, US dollars</span><small>0 for a flat price with no limit.</small><input name="extra" type="number" inputmode="decimal" min="0" max="1000" step="0.01" required value="${e(plan?.extra ?? 2)}"></label>
<label><span>Free trial, days</span><small>0 for none.</small><input name="trial" type="number" inputmode="numeric" min="0" max="90" step="1" required value="${e(plan?.trial ?? 14)}"></label>
<button>${plan ? "Save new price" : "Open the shop"}</button>
${plan ? '<p class="dim">New customers get the new price. Current ones keep theirs.</p>' : ""}</form>` : ""}`);

# The paid service

Customers pay through [Polar](https://polar.sh), which issues their key, renews or cancels it, handles sales tax and pays you out. This small program runs on Cloudflare's free plan. It checks keys, counts usage and reports it to Polar. Nobody has to hand out keys.

## Set it up (once)

**1. Polar.** Create an account and an organisation at [sandbox.polar.sh](https://sandbox.polar.sh) to try everything with pretend money, or at [polar.sh](https://polar.sh) for real. Open Settings, Access Tokens, Create token. Choose *No expiration* and tick read and write for:

`benefits` `checkout_links` `events` `license_keys` `meters` `organizations` `products`

Copy the token. It is shown once.

**2. Cloudflare.** Create a free account, then press

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/DrOgeed/whenbreaks/tree/main/server)

Paste the token as `POLAR_TOKEN` and make up an `ADMIN_PASSWORD` of at least 12 characters.

**3. Your price.** Open `/admin` on the address Cloudflare gives you. Leave the user name empty, enter the password, choose a price and press *Open the shop*. This creates the product, the meter, the key and the buy link in Polar.

To go from the sandbox to real money, replace `POLAR_TOKEN` in Cloudflare (Settings, Variables and Secrets) with one from polar.sh, and save your price again.

## From then on

| | |
|---|---|
| Someone wants to buy | Send them your address. They pay, get their key and see how to install it. |
| They lose or leak the key | They replace it themselves on their Polar purchases page. |
| They cancel or stop paying | Polar ends the key, and uploads and the calendar stop. |
| You want another price | Change it at `/admin`. Current customers keep theirs. |
| You want to give someone free access | Make a 100% discount code in Polar. |
| Polar is down | Known customers keep working for a week, and the usage is billed when it is back. |

## For developers

`npm install`, then `npm test`. The tests run the program in Cloudflare's own runtime against a strict stand-in for Polar, and check every request body against the types in Polar's SDK. `npm run dev` starts it locally; copy `.dev.vars.example` to `.dev.vars` first.

| | |
|---|---|
| `POST /v1/scans` | store and count a scan |
| `GET /v1/usage` | this month's total |
| `GET /v1/upcoming` | failures ahead, over all projects |
| `GET /calendar/<secret>.ics` | the same as a calendar feed |

Send the key as `Authorization: Bearer <key>`. Only a hash of it is stored.

# Running the paid service

One Python file, standard library only, one SQLite database.

## 1. Try it locally

```console
python server/whenbreaks_server.py add-customer "Test Ltd"     # prints an API key once
python server/whenbreaks_server.py serve
WHENBREAKS_KEY=wb_... WHENBREAKS_URL=http://127.0.0.1:8080 whenbreaks
python server/whenbreaks_server.py usage
```

## 2. Put it online

Any host that runs a container and keeps a disk: `docker build -f server/Dockerfile .`. Mount a volume at `/data`, put HTTPS in front, and set `WHENBREAKS_PUBLIC` to the public address. Back up `/data/whenbreaks.db`: it holds the usage you bill from.

## 3. Get paid

[Polar](https://polar.sh) is the merchant of record: it charges the customer's card, handles sales tax and pays you out. Its [country list](https://polar.sh/docs/merchant-of-record/supported-countries) includes Kenya, through Stripe Connect Express. Start in its sandbox.

1. Create a meter that matches the event name `clock_tests_scanned` and sums the metadata field `tests`.
2. Create a monthly subscription product with a metered price on that meter. A Meter Credits benefit gives each customer a free allowance.
3. Create an organisation access token with the `events:write` scope and set `POLAR_TOKEN`. For the sandbox also set `POLAR_API=https://sandbox-api.polar.sh`.
4. For each customer, use the `cus_...` id from `add-customer` as their external ID in Polar.

The server sends usage every five minutes; `bill` sends it at once. Each scan goes out with its own `external_id`, which Polar uses to drop duplicates, so a repeated send is not charged twice.

`suspend CUSTOMER_ID` stops a customer who does not pay; `resume` lets them back in.

## API

| | |
|---|---|
| `POST /v1/scans` | store and meter a scan |
| `GET /v1/usage` | this month's total |
| `GET /v1/upcoming` | failures ahead, over all projects |
| `GET /calendar/<secret>.ics` | the same as a calendar feed |

Send the key as `Authorization: Bearer wb_...`. The database stores only a hash of it.

# Time & Co. — AI-Readiness Layer for Merchants

![Python](https://img.shields.io/badge/python-3.14-blue)
![FastAPI](https://img.shields.io/badge/backend-FastAPI-009688)
![Razorpay](https://img.shields.io/badge/payments-Razorpay%20Test%20Mode-0C2451)
![Gemini](https://img.shields.io/badge/LLM-Gemini%20Flash-8E75B2)
![SQLite](https://img.shields.io/badge/storage-SQLite-lightgrey)

A merchant-side API that makes a small shop transactable by AI buyer agents. A messy raw product catalog is enriched once by an LLM into structured data; agents then browse it, negotiate within hard-coded guardrails, and check out through payments-service and Razorpay Test Mode under a merchant-set spend mandate. Every decision lands in an audit log shown on a live dashboard.

Browse the [live catalog dashboard](https://time-and-co-xdsx.onrender.com/). Hosted checkout runs in Razorpay Test Mode and requires the operator's API key.

- **Catalog** — LLM-enriched descriptions, categories, tags and prices, stored in SQLite and served without per-request LLM calls.
- **Negotiation** — discounts are decided by deterministic rules (≤5% off, order ≥ ₹10,000). The LLM only explains the decision.
- **Mandate** — a spend cap and category scope checked server-side *before* any Razorpay order is created.
- **Audit log** — every enrichment, negotiation, mandate check and payment, rendered on `/`.

## Data model

The catalog, mandates and activity log use SQLite by default and PostgreSQL in the Render operator demo. `CheckoutIntent` stores the authorized terms, the linked payments-service order and whether capture was logged. The dotted links below are logical references.

```mermaid
erDiagram
    CATALOG_ITEMS {
        int id PK
        string raw_name
        text raw_description
        text clean_description
        string category
        json tags
        string price_raw
        float price
        int stock
        string terms
        text enrichment_reasoning
        string enrichment_confidence
        datetime created_at
    }
    MANDATES {
        int id PK
        string agent_id
        float spend_cap
        json category_scope
        string mandate_type
        string status
        datetime created_at
    }
    AUDIT_LOG {
        int id PK
        datetime timestamp
        string actor
        string action
        string decision
        text reason
        string reasoning_basis
        string linked_entity_type
        int linked_entity_id
        json log_metadata
    }
    CATALOG_ITEMS ||..o{ AUDIT_LOG : "linked_entity (catalog_item)"
    MANDATES ||..o{ AUDIT_LOG : "linked_entity (mandate)"
```

## Setup

Use sibling checkouts of this repository and the [full payments-service API](https://github.com/Adithya1217/payments-service). Docker Compose runs the payment API on loopback port 8001 so the catalog can keep port 8000.

1. In `../payments-service`, configure the Compose environment with a local PostgreSQL password and matching `DATABASE_URL`, `API_PORT=8001`, and the Razorpay **Test Mode** key pair. For capture confirmation, configure a signing secret and deliver signed Test Mode capture webhooks to the payment service. On a loopback-only API, use an authorized webhook delivery setup or set `RECONCILIATION_ENABLED=true` in the payments-service Compose environment for its scheduled reconciliation. Follow the [payments-service deploy guide](https://github.com/Adithya1217/payments-service/blob/main/docs/deploy.md#compose-deployment-with-razorpay-test-mode).

   ```sh
   cd ../payments-service
   docker compose up --build --wait api
   ```

2. In `catalog-agent`, use Python 3.14 and fill in `.env` using the configuration below.

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   test -f .env || cp .env.example .env
   python seed.py
   uvicorn main:app --env-file .env --host 127.0.0.1 --port 8000
   ```

3. In another catalog terminal, run `.venv/bin/python demo_agent.py --test-checkout` to order one ₹45 pack of blue pens without Gemini. Open the printed local link, click **Pay**, and complete a [Razorpay Test Mode payment](https://razorpay.com/docs/payments/dashboard/test-live-modes). The page reports signature verification and the terminal prints the receipt once payments-service reports `PAID`. Keep the checkout ID and run `.venv/bin/python demo_agent.py --resume CHECKOUT_ID` after a browser close, pending capture, or temporary service outage. A new purchase run creates a new checkout ID.

## Configuration

| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | Required for model-assisted browsing and negotiation explanations. Seeding and checkout authorization work without it. |
| `PAYMENTS_SERVICE_URL` | Full API origin reachable by the catalog server, for example `http://127.0.0.1:8001`. Use loopback or a trusted private network. The public Render walkthrough cannot process checkout. |
| `RAZORPAY_KEY_ID` | Public `rzp_test_…` key ID for the catalog server and CLI, matching the key configured in payments-service. |
| `RAZORPAY_KEY_SECRET` | Matching Test Mode secret for the catalog server's signature verification and for order creation in payments-service. The browser receives the public key ID. |
| `API_KEY` | Shared key for trusted catalog callers. Required by the payment and Checkout endpoints. When configured, negotiation also requires it. |
| `DB_PATH` | SQLite file location, default `data/store.db`. Keep it across restarts to resume checkouts. |
| `LOG_LEVEL` | Log level, default `INFO`. |
| `API_BASE_URL` | Catalog API origin for the CLI, default `http://localhost:8000`. |

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/` | – | Live AI Activity dashboard |
| `GET` | `/health` | – | Catalog database readiness and, in operator mode, private payments API readiness |
| `GET` | `/catalog` | – | Enriched catalog and merchant checkout price in paise, if available |
| `POST` | `/negotiate` | `X-API-Key` when configured | Rule-checked offer on the merchant price |
| `POST` | `/payment` | `X-API-Key` | Start or retry checkout with `checkout_id` (UUID), `agent_id`, `mandate_id`, `item_id`, `quantity` and optional `requested_discount_pct`. Reuse the UUID and the same terms for retries. |
| `POST` | `/api/create-order` | `X-API-Key` | Start or retry the same authorized checkout. Once linked, the response includes Razorpay `order_id`, `amount` in paise and `currency`. A pending order returns `202`. |
| `POST` | `/api/verify-payment` | `X-API-Key` | Check `checkout_id`, `agent_id` and the three fields returned by Razorpay Checkout against the linked provider order. A verified signature returns `{"verified": true}`. Capture is confirmed by webhook or reconciliation. |
| `GET` | `/payment/{checkout_id}?agent_id=…` | `X-API-Key` | Read current checkout state. A linked Razorpay order is ready for Checkout. Only `PAID` confirms capture. |
| `POST` | `/webhooks/razorpay` | Razorpay signature | Relay Test Mode events to the private payment API in operator mode |
| `GET` | `/audit-log` | – | Decision timeline |

Checkout uses prices and categories maintained by the merchant in `payment.py`. The seeded range-priced pencil box and variable combo are browse-only. The shared API key grants trusted callers access to the catalog's payment routes. The server checks that the declared buyer owns the mandate and that the purchase fits its status, scope and cap.

## Tests

```sh
pip install httpx2
python test_negotiate_logic.py
python -m unittest -v test_checkout
```

## Deployment

**Docker**

```bash
docker build -t time-and-co .
docker run -p 8000:8000 --env-file .env -v time-and-co-data:/app/data time-and-co
```

The container seeds an empty database on start, runs as a non-root user, persists SQLite on the `/app/data` volume, and exposes a `HEALTHCHECK` against `/health`. The seed loads `data/seed_data.json`, a pre-enriched catalog snapshot, so no enrichment run is needed.

**Render Free operator checkout**

Use the repository root as the Docker build context and `./Dockerfile` as the Dockerfile. Clear any Render Docker Command override so the image can run `python start.py`. Set the health check path to `/health`. The catalog listens on `0.0.0.0:$PORT`. The image runs the pinned full payments-service on `127.0.0.1:8001` in operator mode. BuildKit checks the public source archive's SHA-256 and installs the payments project's locked dependencies into a separate Python 3.11 environment. [Render Docker configuration](https://render.com/docs/docker)

Set these variables in Render at runtime:

| Variable | Value |
|---|---|
| `CHECKOUT_MODE` | `operator` enables the demo. The image defaults to `browse`, which uses SQLite and disables checkout. |
| `CHECKOUT_DATABASE_URL` | Direct Neon connection URI for the dedicated `checkout_demo` database. Use `sslmode=verify-full&channel_binding=require`. The image verifies the database host against its CA bundle. Both apps use this database. |
| `API_KEY` | Random shared key for the trusted operator running the CLI. |
| `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` | Matching Razorpay Test Mode pair. |
| `RAZORPAY_WEBHOOK_SECRET` | Signing secret for the Test Mode webhook at `https://YOUR-SERVICE.onrender.com/webhooks/razorpay`. Subscribe to `payment.captured`. |

Startup applies the payments migrations and seeds the catalog before serving requests. Public traffic reaches the catalog and one webhook endpoint. The webhook passes the original body, signature and event ID to the private API, which verifies and deduplicates it. Current checkout and payment records persist in PostgreSQL across deploys. Starting with a fresh database seeds a fresh catalog. [Neon TLS](https://neon.com/docs/connect/connect-securely) · [Razorpay webhook validation](https://razorpay.com/docs/webhooks/validate-test)

In the operator's local CLI environment, set `API_BASE_URL` to the HTTPS catalog URL, use the same `API_KEY` and set the matching public `RAZORPAY_KEY_ID`. Run `python demo_agent.py --test-checkout` to buy one ₹45 demo pack without Gemini. Complete the payment in Razorpay Test Mode and keep its checkout ID. After a redeploy, run `python demo_agent.py --resume CHECKOUT_ID` and check the paid receipt. Send a request to wake Render before starting the CLI or testing a webhook. Scheduled reconciliation runs while the service is awake and can recover a capture after the order has been waiting for ten minutes. [Render Free idle behavior](https://render.com/docs/free#spinning-down-on-idle)

To rehearse locally with a fake provider and disposable TLS PostgreSQL, build with `docker build --platform linux/amd64 -t catalog-operator-local:verify .` and run `python3 tests/operator_smoke.py catalog-operator-local:verify`. The smoke test requires Docker and OpenSSL.

The `Procfile` remains available for a native runtime with a separately hosted private payments API.

**CI** — `.github/workflows/ci.yml` installs dependencies, runs the guardrail and checkout checks and smoke-imports the app on every push.

## Project layout

```
main.py             FastAPI routes
models.py           SQLAlchemy schema
negotiate.py        Deterministic discount rules + LLM explanation
payment.py          Merchant pricing, mandate checks and payments-service client
checkout.py         Human-in-the-loop Checkout flow (Razorpay needs a human step)
audit.py            Audit-log writer
llm.py              Gemini client with retry and model fallback
enrich.py           Per-item LLM enrichment
seed.py / run_enrichment.py   One-time data setup
demo_agent.py / console_ui.py  Sample buyer agent and its terminal UI
static/dashboard.html          Merchant dashboard
storefront/                    Static storefront page
```

## Limitations

- Test Mode requires a human to complete Checkout. The CLI polls payments-service, which needs a signed capture webhook or reconciliation to reach `PAID`.
- One mandate is a single-transaction cap, not a running balance.
- Single merchant and seeded mandate. Hosted checkout is an operator-only Test Mode demo using a shared key.
- `/catalog`, `/audit-log` and the dashboard are public; put them behind your proxy's auth if the data is sensitive.

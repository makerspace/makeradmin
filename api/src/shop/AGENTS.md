# Shop and payments (`api/src/shop/`)

Webshop, Stripe payments, subscriptions, gift cards and accounting export. Mistakes here charge members the wrong amount or break the bookkeeping, so keep changes small and covered by tests.

## How Stripe and Makeradmin relate

- Makeradmin is the source of truth. Stripe products and prices are created and updated from Makeradmin products (`stripe_product_price.py`, `stripe_setup.py`).
- The link to a Stripe product is stored in the database. Prices are found through their `lookup_key`. The Stripe customer id is stored on the member.
- Read the module docstring in `stripe_subscriptions.py` before changing subscriptions. It explains scheduling, binding periods, and why the first payment is a regular purchase.
- `docs/src/dev-guide/shop.md` has the same relationships in short form. Update it when they change.

## Rules

- Amounts are `Decimal`. Do not introduce `float` for money.
- Never use live Stripe keys in development or tests. `api.py` asks for confirmation when live keys are used in dev mode, and the system tests refuse to run with them.
- Stripe calls back to `POST /webshop/stripe_callback`. To receive webhooks locally, run `stripe listen --forward-to http://localhost:8010/webshop/stripe_callback` and put the signing secret in `.env` as `STRIPE_SIGNING_SECRET`. Tests poll Stripe instead and do not need this.
- `stripe` is pinned to an exact version in `pyproject.toml`. Do not upgrade it as part of other work.

## Tests

- Unit tests are in `test/` and `accounting/test/`.
- Tests that talk to Stripe need test keys in `STRIPE_PRIVATE_KEY` and `STRIPE_PUBLIC_KEY`. Webshop system tests are skipped without them, so a local `make test` without keys does not cover payments.
- CI runs the Stripe tests in a separate `stripe-tests` job, one run at a time, with keys from repository secrets.

## Accounting

`accounting/` exports transactions as SIE files and checks them against Stripe. The transaction fee is spread over the products in a transaction in proportion to their price, with rounding corrections so the total matches. A change to this logic needs a test in `accounting/test/` with the expected amounts written out.

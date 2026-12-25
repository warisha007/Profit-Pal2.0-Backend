# Billing and subscriptions (M13)

## How it fits together

- **Plans** (`plans`) say what a plan costs (monthly, optional yearly) and, through **plan features**
  (`plan_features`), what it includes: feature switches (scenarios, imports, alerts, sales orders,
  AI assistant, AI in quick entry) and monthly allowances (AI credits, report exports, team members).
- **Subscriptions** (`subscriptions`, with `subscription_items` and the history in
  `subscription_events`) link a business to a plan, a billing interval, a paid-until date and, when
  something goes wrong, a grace period.
- **Entitlements** (`app/modules/billing/entitlements.py`) are the one place that decides what a
  business may use. Features and allowances ask it, nothing else. It reads the subscription and plan
  on every request (no caching), so a downgrade, cancellation or expiry applies on the next request.
- **Providers** sit behind one interface (`app/modules/billing/providers`): `polar`, `paddle`
  and `sandbox` (development and tests). Staff-recorded payments (`manual`) keep working beside them.
- **Webhooks** (`POST /api/v1/webhooks/{provider}`) tell ProfitPal what happened. They are verified,
  stored once (`webhook_events`) and applied once.

## Plan states

| State | When | What the business gets |
|---|---|---|
| `trial` | Free trial running | The plan |
| `active` | Paid up | The plan |
| `grace` | A paid period ended, or a payment failed | The plan, until the grace period (setting `billing_grace_days`, default 7) ends |
| `expired` | No subscription, cancelled, or the grace period/trial ended | Nothing: the account is locked (billing, settings, support and data download stay open) until it pays. There is no free plan. |

A trial that ends unpaid has no grace period. Cancelling "at the end of the period" keeps the plan
until that date.

## Switches (Admin → Settings → Billing)

- **Online payments** (`online_payments_enabled`, default **off**): customers can't pay online and
  staff record payments by hand. Turn it on only after a provider works end to end.
- **Enforce plan limits** (`billing_enforced`, default **off**): until it is on, nobody is locked out
  of anything; plans and usage are still worked out and shown. Turn it on once plans, prices and
  allowances are what you want.
- **Grace period** (`billing_grace_days`).
- Admin → Plans & subscriptions → **Payment providers**: switch each provider on after its keys are set.

## Provider keys (server `.env` only: never in the database, admin pages or frontend)

```
# Paddle (cards, outside Pakistan). Use the sandbox keys first.
PADDLE_API_KEY=...
PADDLE_WEBHOOK_SECRET=...            # the endpoint secret (pdl_ntfset_...)
PADDLE_ENVIRONMENT=sandbox           # or live

# Polar (polar.sh): the payment provider for ProfitPal
POLAR_ACCESS_TOKEN=...               # Polar -> Settings -> Developers -> Organization Access Token
POLAR_WEBHOOK_SECRET=...             # the secret shown when you add the webhook endpoint
POLAR_ENVIRONMENT=sandbox            # or production

# Where checkout sends people back to
BILLING_RETURN_URL=https://your-app.example/billing

# Development and tests only; refused in production
BILLING_SANDBOX_SECRET=...
```

Webhook URLs to give each provider: `https://<api host>/api/v1/webhooks/paddle` and
`https://<api host>/api/v1/webhooks/polar`.

In **Plans** (Admin → Plans & subscriptions → "What it includes"), set each plan's Paddle price ids.
Coupons used with card checkout need the matching Paddle discount id.

## What is verified, and what is not

- Paddle: the webhook signature (`Paddle-Signature: ts=...;h1=...`, HMAC-SHA256 of `ts:body`, five
  minute replay window, several `h1` values while a secret rotates) follows Paddle's documentation.
  Checkout, cancel, plan change, full refund and the payment-method link use Paddle Billing's API as
  documented but **have not been run against Paddle's sandbox**.
- Polar: the webhook signature (Standard Webhooks: `webhook-id`, `webhook-timestamp`,
  `webhook-signature`, HMAC-SHA256, five minute replay window), the event mapping (`order.paid`,
  `order.refunded`, `subscription.canceled`, `subscription.revoked`, `subscription.past_due`) and the
  API calls (checkout, cancel, plan change, refund, customer portal) follow Polar's documentation but
  **have not been run against Polar's sandbox**. Set the plan's Polar product id in Admin -> Plans.
- Everything else (idempotent webhooks, retries, grace periods, entitlements, invoices, coupons,
  refunds) is covered by automated tests using the sandbox provider.

## Go-live checklist

1. Put the provider's **sandbox** keys in `.env`, switch the provider on, switch **Online payments** on.
2. Make a test purchase with the provider's test card. Check: payment, invoice and subscription
   appear; the webhook shows "processed" under Webhooks; sending the same webhook again changes nothing.
3. Fail a payment (the provider's declining test card): the customer sees the notice and keeps the plan
   during the grace period.
4. Refund it; cancel it; change plan.
5. Switch to live keys, repeat once with a real small payment, then **Enforce plan limits** when ready.
6. Schedule `python -m scripts.run_billing` daily (renewal invoices, dates that passed, webhook
   retries) and `python -m scripts.prune_activity`.

## Never stored

ProfitPal never receives card numbers or security codes: customers type them on the provider's own
checkout page. A payment method is kept as brand, last four digits and expiry, as the provider reports
them (anything longer than four digits is cut to the last four). Stored webhook payloads have any
card-number-like field (`number`, `card_number`, `pan`, `cvv`, `cvc`, `security_code`) removed first.

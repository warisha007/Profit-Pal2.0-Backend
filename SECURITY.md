# Security

This documents what is implemented now. Items under "Planned" are not implemented.

## Authentication

- ProfitPal stores **no passwords**. Sign-up, sign-in, password reset and email verification
  happen at **Supabase Auth**, which issues asymmetrically signed JWTs (the project must use
  JWT signing keys, not the legacy shared secret; this project uses ES256).
- Supabase anonymous sessions (`is_anonymous: true`) are rejected. Accounts need an email.
- Email confirmation must be enabled in Supabase (Auth -> Sign In / Providers -> Email ->
  "Confirm email"), so unverified addresses cannot obtain a session.
- `app/infrastructure/authentication/token_verifier.py` verifies every bearer token:
  - **algorithm allow-list** (`EdDSA`, `ES256`, `RS256`). `none` and `HS*` are rejected by
    configuration validation and again per token, before key lookup (prevents algorithm confusion).
  - **signature** against the provider's JWKS (cached; unknown `kid` triggers a refresh for
    key rotation).
  - **`exp`, `iat`, `iss`, `aud`, `sub` required**. Expiry, not-before, issuer and audience are
    checked with a small leeway (`AUTH_LEEWAY_SECONDS`, default 30 s).
- Key server unreachable gives `503` (not `401`, so clients do not sign users out).
- Identity is never read from request bodies. Accounts are provisioned from the verified `sub`
  and `email` claims on first request.
- The sign-up name (`user_metadata.full_name`) is **user-editable at Supabase**, so it is
  untrusted: it is stored only if it meets the same rules as a name set via `PATCH /users/me`
  (`app/modules/users/rules.py`), otherwise the account starts without a name.
- Local development uses `scripts/dev_auth.py` (throwaway Ed25519 key, `AUTH_JWKS_FILE`).
  Settings validation **forbids `AUTH_JWKS_FILE` in production**.

## Authorization

- **RBAC** (`app/modules/access/`). Routes require a **permission**, never a role:
  `access: Annotated[AccessContext, require_permission(Permission.X)]`. The role-to-permission
  map lives in `permissions.py`; modules add their permissions there.
  - Platform role on `users.platform_role`: `user` (`account.read`, `account.update`) or
    `super_admin` (also `admin.access`).
  - Business role `owner` (`business.read`, `business.manage`), derived from owning the
    business. No team members exist, so it needs no table.
- **Release A: at most one super admin**, enforced by a partial unique index in the database.
  Assigned only via `python -m scripts.set_super_admin --email ...`. There is no API endpoint.
- `GET /users/me` returns `businessRole` and `permissions` so the frontend can hide UI. That is
  convenience only: every request is checked again by the API.
- Deactivated accounts (`is_active = false`) get `403 account_disabled`.

| Status | `error.code` | Meaning |
|---|---|---|
| 401 | `authentication_required` | No bearer token |
| 401 | `invalid_token` | Bad signature, expired, wrong issuer/audience, anonymous, no email |
| 403 | `permission_denied` | Signed in, but the role lacks the permission |
| 403 | `account_disabled` | Account deactivated |
| 409 | `business_not_set_up` | Business permission requested before the business exists |

## Database access (Supabase)

- Business data lives in Supabase PostgreSQL and is reached **only through the ProfitPal API**,
  which connects as the table owner.
- Supabase's Data API (reachable with the public publishable key) is locked out: every table has
  **RLS enabled with no policies**, and the `anon` / `authenticated` roles have no privileges on
  our tables, sequences or functions (also for future objects, via default privileges). See
  migration `b4e1c9d27a3f`. The integration suite fails if any table lacks RLS.
- The frontend never queries tables with supabase-js. It uses Supabase for the auth session only.
- The database password and the Supabase secret/service-role key are server-side secrets
  (Render environment, local `.env`). The frontend never needs either.

## Tenant isolation

- Every account owns at most one `businesses` row (`owner_user_id` UNIQUE). All future financial
  data must reference a business.
- The tenant is **derived from the verified token** (`CurrentBusiness` dependency ->
  `get_business_for_owner`). No endpoint accepts a business ID from the client.
- Module rule: every query on tenant data filters by the business from `CurrentBusiness`.
  Integration tests assert that two accounts only ever reach their own business.
- **Per-tenant Row-Level Security policies: evaluated, not enabled yet.** (RLS is on, but only
  to block the Data API.) With app-level scoping derived from the token, per-tenant policies are
  defence in depth. Plan for when financial tables exist: a non-owner app
  role, `SET LOCAL app.business_id` per transaction (compatible with the transaction-mode
  pooler), policies on each tenant table, and migrations run by the owner role.

## API protections

| Protection | Implementation |
|---|---|
| Input validation | Pydantic v2 schemas. Request bodies reject unknown fields (`RequestSchema`), which blocks mass assignment. |
| Safe errors | Standard envelope. Internal messages and stack traces never returned. Validation errors omit the submitted input. |
| CORS | Explicit allow-list. `*` rejected. https-only in production. No credentials (bearer tokens). |
| Body size | 1 MiB default (`MAX_REQUEST_BODY_BYTES`), enforced for chunked bodies too. |
| Security headers | `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, HSTS in production. |
| SQL injection | ORM / bound parameters only. The two `SET LOCAL` statements interpolate validated integers. |
| Docs exposure | `/docs` and `/openapi.json` off by default in production. |
| Request IDs | Incoming IDs accepted only if they match `[A-Za-z0-9._-]{8,64}` (no log injection). |

## Secrets and logging

- Secrets come from environment variables only. `.env` files are gitignored. Settings hold
  database URLs as `SecretStr` (hidden in `repr`).
- Logs never contain query strings, SQL parameters, tokens or passwords. The log formatter
  redacts sensitive keys (`password`, `token`, `authorization`, `api_key`, ...), bearer tokens,
  JWT-shaped strings and `user:password@` in URLs.
- The DB health check logs only the exception class. Driver messages can include hosts and users.
- Production requires `sslmode=require` (or stricter) on database URLs.

## Frontend (Vercel)

- **Content-Security-Policy**, generated at build time as a `<meta>` tag
  (`vite.config.ts`) from the same `VITE_SUPABASE_URL` / `VITE_API_URL` the app uses, so it allows
  exactly this deployment's Supabase project and API: `script-src 'self'` (no inline scripts, no
  eval), `connect-src` limited to self + those two origins, `object-src 'none'`, `base-uri` and
  `form-action 'self'`. `style-src` allows inline styles (Radix injects `<style>` for scroll
  lock); styles cannot run code. Zod runs with `jitless` so it never probes `new Function`.
- `vercel.json` headers add what a `<meta>` CSP cannot: `frame-ancestors 'none'` and
  `upgrade-insecure-requests`, plus HSTS, `Permissions-Policy` (camera, microphone, geolocation,
  payment, USB off), `Cross-Origin-Opener-Policy: same-origin`, `nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin` (keeps email-link
  codes out of `Referer`).
- The Playwright smoke tests build with this CSP and fail on any reported violation.
- The Supabase session lives in `localStorage` (supabase-js default). Script injection would
  expose it; the CSP and React's escaping (no `dangerouslySetInnerHTML` anywhere) are the
  mitigation. Permission checks in the UI only hide controls; the API enforces everything.

## Supabase project settings (dashboard, not in code)

| Setting | Required value | Status |
|---|---|---|
| Email provider -> Confirm email | On | Verified 2026-11-28 (`mailer_autoconfirm: false`) |
| Anonymous sign-ins | Off | Verified 2026-11-28 (also rejected by the API) |
| Minimum password length | 8 (matches the frontend; Supabase default is 6) | To confirm |
| Secure email change | On (confirm on old and new address) | To confirm |
| Leaked password protection | On (needs the Pro plan) | To confirm |
| URL Configuration -> Site URL / Redirect URLs | The app's own origins only, no wildcard hosts | To confirm |
| Custom SMTP | On, sender "Profit Pal" (built-in mailer only reaches team members) | To do |
| Auth rate limits | Defaults or stricter | To confirm |

If email confirmation were ever switched off, anyone could start a session for an address they do
not own and reserve it here (`users.email` is unique), so this setting is load-bearing.

## Dependency scanning

```powershell
npm audit                                                   # in the frontend repo
.\.venv\Scripts\pip-audit -r requirements.txt --require-hashes --disable-pip   # backend runtime
.\.venv\Scripts\pip-audit -r requirements-dev.txt --require-hashes --disable-pip
```

Last run 2026-11-28: no known vulnerabilities in any of the three.

## Reviews

**M01 (auth and access), 2026-11-28.**
- Fixed: the sign-up name from `user_metadata` was stored unvalidated. A name over 120 characters
  or containing NUL made every request from that account fail with 500; invisible and bidi
  characters bypassed the profile rules. Now validated (see Authentication).
- Fixed: the frontend had no Content-Security-Policy (see Frontend).
- Fixed in M02: the onboarding prototype kept its draft in `localStorage` under one key for all
  accounts. The prototype is gone, setup data lives on the server, the browser keeps only the
  wizard's step number (per account), and the old key is deleted on the setup page.
- Checked, no issue: token verification (algorithm allow-list, issuer, audience, expiry, key
  rotation), RBAC and tenant derivation, open redirects after sign-in (internal paths only, from
  router state), email-link errors (fixed wording, nothing reflected), current-password re-check
  before email or password changes, user enumeration (password reset answers the same either
  way), session cache cleared on sign-out.

**M02 (business setup), 2026-11-29.**
- Tenant isolation: the business always comes from the token; every list query and lookup filters
  by it (`app/shared/lists.py`), so another business's ID answers 404. A project can only link to
  a client of the same business. Covered by integration tests.
- Mass assignment: request bodies reject unknown fields; ownership, IDs and onboarding state are
  never accepted from the client.
- Money: amounts are strings validated to the currency's decimals (floats rejected, nothing
  rounded); display settings are stored apart from the currency and never touch amounts.
- Text: names reject control and invisible characters (`app/shared/text.py`).
- Fixed: lists had no size limit, so a script could create rows without end. Each list now holds at
  most 1,000 items (`MAX_ITEMS_PER_LIST`, 409 `list_full`).
- Dependency scans after adding `tzdata`: no known vulnerabilities.

**M03 (transactions, recurring, attachments, quick entry), 2026-11-29.**
- Tenancy: transactions, templates, attachments and history are looked up with the caller's
  business; a category, product, service, client or project from another business answers 404.
- Integrity: every create/edit/archive/restore/confirm/attach writes an append-only audit event
  (actor, time, changed fields before/after) in the same database transaction. Edits must send
  the version they were based on (409 `version_conflict`), so a stale tab can't overwrite a
  newer change. The base currency locks once transactions exist (amounts are never converted).
- Money: amounts validated to the currency's decimals, floats refused; totals computed in SQL
  over NUMERIC; drafts and archived rows never count.
- Attachments: PDF/JPG/PNG/WEBP only, decided from the file's first bytes; max 10 MB (a larger
  body limit applies only to the upload route); storage paths are generated (the client's file
  name is display-only and sanitised); files live in a private bucket and are only served
  through the API after the ownership check, as downloads; at most 20 per transaction.
- Quick entry: rules run on the server first. Only the parts they can't read go to the AI chain,
  with the business's category/product/service/client names for context; no other records are
  sent. Every AI proposal is checked (amount must be written in the note, names must exist,
  kind/date validated) and nothing is saved until the user presses "Save all". Daily AI limit
  per business (`AI_DAILY_LIMIT_PER_BUSINESS`). Note: free AI providers may log prompts, so
  users are told to enter business transactions only.
- Abuse limits: batch save max 50 items; recurring templates max 200 per business, each
  creating at most 24 drafts per catch-up; search text max 100 characters, LIKE wildcards
  escaped.
- Fixed during review: no cap on recurring templates (added).
- Dependency scans after adding `python-multipart`: no known vulnerabilities.

**M04 (import, export, deletion), 2026-11-29.**
- Uploads: 5 MB, 10,000 rows, 50 columns, 1,000 characters per cell; .xlsx is opened read-only,
  its unpacked size is capped (60 MB, zip bombs), openpyxl uses defusedxml (XML entity attacks)
  and formulas are never evaluated (only saved values are read). Old .xls is refused. The file
  itself is not stored; only its rows, as text, in the business's staged import.
- Imported text has control/invisible characters removed and lengths capped; every row goes
  through the same rules as manual entry (currency decimals, date window, category kind).
- Confirm is one database transaction; revert archives exactly the batch's transactions; upload,
  confirm, revert and every export write audit events. Imports, rows, templates and exports are
  scoped to the caller's business (another business's import answers 404).
- CSV exports and the error report neutralise spreadsheet formulas (`=`, `+`, `-`, `@`).
- Deletion: owner only, typed business name, 7-day cooling-off, super-admin script that refuses
  early (PRIVACY.md).
- Fixed during review: uploads were unlimited (each stores up to 10,000 rows): now 30 per business
  per day (409 `upload_limit`); the uploaded file name is cleaned like other imported text.
- Dependency scan after adding openpyxl: no known vulnerabilities.

**M05 (calculation engine), 2026-11-30.**
- The engine (`app/engine`) is pure: no database, network or clock (a test fails if it imports
  SQLAlchemy, FastAPI, HTTP clients or app modules). Every division is guarded; a zero or
  meaningless base gives "not available", never an exception, 0 or infinity. Decimal precision
  and rounding are set inside the engine's own context.
- Metrics, data quality and balance checks are scoped to the caller's business; another
  business's tax line on a transaction answers 404; category roles are checked against the kind.
- Inputs are bounded: periods at most 50 years, target margin 0–<100, balance amounts within the
  money column; cash checks capped at 20 per business per day (409 `check_limit`).
- Balance checks and their changes are audited. No new dependencies.

**M06 (products, orders, overhead), 2026-12-01.**
- Orders, order lines, cost components, channels, projects and the overhead rule are scoped to
  the caller's business; another business's product, channel, tax line, category or item answers
  404 (tested). Writes need the manage permission; the rule preview is read-only.
- Inputs are bounded: 100 lines per order, 20 cost components, 200 pool categories and manual
  shares, money and quantities within the column limits, printable text with length caps.
- Transactions created by an order change only through the order (409 `order_owned` otherwise,
  except payment follow-up), so an order and its ledger entries can't drift apart. Edits and
  cancellations archive the old transactions (never delete); refunds can't exceed the order.
- Every posted transaction, order change, refund and rule change writes an audit event.
- Workspace deletion now removes the new tables, and `balance_checks` (missed in M05: deleting a
  business with a cash check would have failed). Exports include orders and cost components
  (formula-escaped like every CSV). No new dependencies.

**M07 (dashboard and trends), 2026-12-02.**
- Trends and drill-downs are read-only and scoped to the caller's business, like every metric.
- Drill-down filters only narrow a business-scoped transaction query: category ids are parsed as
  UUIDs (malformed ids answer 422) and capped at 200; dates are validated as dates.
- Trends are bounded: weekly buckets for at most about three years, monthly within the 50-year
  limit, so one request can't build an unbounded number of buckets.
- The dashboard shows engine numbers only; the summary sentence is built from them, with no
  free-text input. No new dependencies (Recharts and date-fns were already installed).

**M09 (alerts), 2026-12-02.**
- Alerts, rule settings and feedback are scoped to the caller's business (another business's
  alert answers 404). Changing a rule needs the manage permission; thresholds are checked against
  each rule's allowed range; every rule change and dismissal is audited.
- Alerts store only figures and transaction filters as evidence, never free text from users;
  evidence links go through the normal business-scoped transaction list.
- Evaluation is bounded: on demand at most every 15 minutes unless refreshed, plus the scheduled
  script (one business's failure doesn't stop the others). No new dependencies.

**M10 (AI assistant), 2026-12-03.**
- Per-business context only: tools take the business from the signed-in user, never from the
  prompt; the model sees only the facts of that one answer (no ids, no other businesses). Tested.
- The model can't act: no tool choice beyond a fixed list, no arithmetic, no writes. Its JSON is
  validated (Pydantic); any number not in the facts makes the answer fall back to the template.
- Natural-language entry still only creates drafts the user confirms (M03); the assistant never
  posts transactions.
- Questions are stored per business (RLS) and never logged; provider failures log model and
  status only. Daily cap of 50 questions per business (409 `ai_limit`); usage recorded without text.
- Prompt injection: a question can at most change the wording of an answer built from verified
  facts; it can't reach other data or tools. Answers carry a "not financial, tax or legal advice"
  note. No new dependencies.

**M11 (scenarios and budgets), 2026-12-03.**
- Scenarios have no write path to transactions: they read the period through the engine input,
  modify an in-memory copy (frozen models) and run the same engine. A test checks the
  transactions' count, amounts and versions are unchanged after a run.
- Inputs bounded (percentages -100..1000, monthly amounts and budgets within the money column);
  at most 100 saved scenarios per business; budgets only for the business's own categories.
- Scenarios and budgets are scoped to the caller's business; changes need the manage permission.
  No new dependencies.

**M12 (Super Admin platform), 2026-12-03.**
- Platform roles Super Admin / Admin / Support with a permission matrix in code; the API checks a
  permission on every admin route (tested per role). The super admin role is still only set by
  the server script; the API can't create another.
- Financial privacy: staff get no business permission from their role. A workspace is visible
  only through a support session: one business, a recorded reason, 5–60 minutes, read-only
  (every non-read request is refused at the access layer), every request logged with path, ended
  or expired sessions and other staff's sessions refused, and a banner in the UI. Admin lists
  show accounts and business names only, never figures.
- Account states are distinct: deactivated and suspended are reversible; deleted anonymises the
  identity and can't be undone; staff can't change themselves or (unless super admin) other staff.
  Each change is stored with reason and actor; every admin action is in admin_actions.
- Online payments stay on hold: payments are recorded by staff, refunds can't exceed the payment.
- Known limit: while staff view a business, the normal automatic jobs of a page (recurring drafts,
  alert evaluation) may run as they would for the owner; staff can't write anything themselves.

**Admin dashboard hardening, 2026-12-04.** Every /admin request passes `platform/guard.py`
before its own permission check:
- Rate limit per account: 240 reads and 30 changes a minute (429 with Retry-After). In memory,
  per process; with several API processes, put a shared limit at the proxy as well.
- Staff only: a normal account's attempt is refused and recorded (`admin_access_denied`).
- Optional IP allow-list (`admin_ip_allowlist`, addresses or ranges). Saving a list that
  excludes the caller's own address is refused, so the super admin can't lock themselves out.
  Blocked attempts are recorded (`admin_ip_blocked`). Behind a proxy, run uvicorn with
  `--proxy-headers --forwarded-allow-ips=<proxy>` so the address can't be spoofed.
- Recent sign-in: the token's `amr` timestamps (set by Supabase when the password or another
  sign-in method is used, not changed by session refresh) must be within `admin_reauth_hours`
  (default 12), so a stolen long-lived session can't keep using the dashboard.
- In the browser: the dashboard signs out after `admin_idle_minutes` of inactivity (default 15),
  clears cached admin data on sign-out, and is marked noindex. Deleting an account needs a reason
  and the email typed; every status change needs a reason.
- Account approval (`require_account_approval`): new accounts start as `pending` and can't use
  the app until staff approve them (`account_approved` in the audit log).
- Settings are validated against a typed catalogue (type, range, length) and each one is enforced
  in code; unknown keys are refused.
- Recommended for production: turn on Supabase MFA for staff accounts.

**Support tickets and customer notes, 2026-12-04.**
- Customers see only their own tickets (anyone else's returns 404) and never internal notes or
  which staff member replied. Staff routes sit behind the admin guard; replying, changing status
  and adding notes need the support permission; assigning a ticket to someone else needs
  users.manage, and tickets can only go to staff.
- Flood limits: 10 open tickets and 20 new tickets a day per customer (429). Messages up to 5,000
  characters; control and invisible characters refused (line breaks allowed).
- Replies, internal notes, status/priority/assignment changes and customer notes are recorded in
  the audit log. The page asks customers not to send passwords or card numbers.

**Security monitoring and feature flags, 2026-12-04.**
- `security_events` records, automatically: invalid sign-in tokens, a customer trying the admin
  area, IP allow-list blocks, request-limit hits, re-sign-in prompts, a staff sign-in from a new
  device or address, role changes, changes to Security/Accounts settings, account status
  changes, data exports and support sessions. Events are throttled to 30 per minute per source
  (IP or account), so floods don't become database load.
- Detection rules raise `security_alerts` (repeats raise the count of the open alert):
  20+ invalid tokens from one IP in 10 minutes; 3+ admin attempts by a customer in an hour;
  3+ request-limit hits in an hour; 10+ exports by one account in a day; staff sign-in from a
  new device/address; 4+ sign-in addresses for one account in a day. Staff review or dismiss
  each with a note (audited).
- `api_activity`: requests per hour by API area and result (2xx/4xx/5xx), counted in memory and
  written once a minute.
- Feature flags (scenarios & budgets, imports, alerts, sales orders): off for everyone or per
  business; enforced by the API (403 `feature_disabled`) and hidden in the menu. Exports are
  never flagged, so customers can always download their data.
- CORS now allows the `X-Support-Session` header, needed for support sessions when the frontend
  and API are on different origins.
- Not covered: failed password attempts happen at Supabase and aren't visible to the API
  (Supabase rate-limits them). Reading Supabase's auth logs needs a management access token.

**Billing and subscriptions (M13), 2026-12-10.** See BILLING.md.
- No raw card data: customers pay on the provider's checkout page. ProfitPal keeps only the
  provider's description of a payment method (brand, last four digits, expiry) and strips
  card-number-like fields from stored webhook payloads. The customer billing API has no field for
  card details.
- Webhooks: the signature is checked on the raw body (Paddle: HMAC-SHA256 with a 5-minute replay
  window; Polar: Standard Webhooks HMAC-SHA256) before anything is
  stored; a bad signature is a 401 and a `webhook_signature_invalid` security event. Each event is
  stored once (unique provider + event id) and a payment's provider id is unique, so a repeat or a
  retry can never create a second payment. A failed event is kept with its error and retried (up to 5
  attempts, with back-off) and can be retried by staff.
- Provider keys live only in the server's private settings. Provider on/off and the online payments
  switch are super-admin only and audited (`payment_provider_changed` security event).
- Entitlements are worked out from the subscription on every request, so a downgrade or expiry
  takes effect immediately; enforcement is off until the super admin turns it on.
- Customers can only read and change their own subscription, payments and invoices; an invoice that
  isn't theirs looks like it doesn't exist. Staff billing routes need the billing permissions.
- The full "download all my data" export is never limited by a plan.

## Security audit, 2026-12-22

Checked and in place:
- **Secrets**: no keys, passwords or tokens in the code or anywhere in the git history (53 commits
  scanned). `.env`, `.env.*`, `.dev-auth/` are git-ignored; only `.env.example` files are tracked.
  Server keys (database, Supabase service role, AI, Polar) live only in the server's environment;
  the frontend holds only public `VITE_` values (Supabase URL and publishable key). The production
  bundle contains no secret and ships no source maps.
- **Authentication**: Supabase Auth issues the tokens; the API checks signature (JWKS), allowed
  algorithm, expiry, issuer and audience, and refuses anonymous sessions. Passwords never reach
  ProfitPal: Supabase stores them hashed (bcrypt).
- **Authorization and tenancy**: every endpoint except the health checks and the signed payment
  webhooks needs a signed-in account and a permission (checked by an automated scan of all routes).
  Business data is always filtered by the caller's own business; the tenancy tests cover it.
- **Admin area**: platform staff only, recent sign-in required, optional IP allow-list, its own rate
  limit, every action audited; normal accounts are sent home without any hint it exists.
- **Input**: request bodies reject unknown fields and strip whitespace; text is checked for control
  characters; file imports are size and row limited (openpyxl read-only + defusedxml).
- **XSS**: React escapes all output; no `dangerouslySetInnerHTML`, `eval` or `innerHTML`; the
  frontend's CSP allows scripts only from its own origin. The printable invoice escapes every value.
- **Rate limiting** (new): per network address (600/min) in middleware, per account (300/min) and a
  stricter 30/min for AI, imports, exports and support messages. 429 with `Retry-After`. Limits are
  per server process (exact with one instance; use a shared store if you scale out). Settings:
  `RATE_LIMIT_PER_IP`, `RATE_LIMIT_PER_USER`, `RATE_LIMIT_HEAVY`, `RATE_LIMIT_ENABLED`.
- **Signing-key refreshes** (new): a token with an unknown key id refreshes Supabase's keys at
  most once every 30 s, so made-up key ids can't make every request call Supabase.
- **CORS**: explicit origins only (`*` refused; https required in production); credentials off.
- **Security headers**: API sends nosniff, `X-Frame-Options: DENY`, no-referrer, `no-store`,
  Permissions-Policy, COOP, a deny-all CSP (the invoice page may only style itself) and HSTS in
  production; the server header is turned off in `render.yaml`. Vercel serves the frontend with
  CSP, HSTS, frame denial, nosniff, Permissions-Policy and COOP.
- **Debug**: API docs and OpenAPI are off in production; errors return a generic message with a
  request id, never a stack trace; the query string is never logged.
- **Database**: production URLs must use `sslmode=require`; every table has row-level security with
  no policies, so Supabase's Data API can't read them; statement timeout 15 s.
- **Dependencies**: `pip-audit` finds no known vulnerabilities; `npm audit` finds none (two dev-tool
  advisories fixed with `npm audit fix`); unused packages removed (four Radix packages, Vitest UI,
  ESLint, which the project doesn't use: linting is oxlint).

To do in the Supabase dashboard (can't be done from code):
- Authentication > Providers > Email: **Confirm email ON** (email-based free use relies on it).
- Authentication > Policies: minimum password length 8+, **leaked password protection ON**.
- Turn on **MFA** for the super admin account.
- Never paste the service-role or secret key anywhere but the server's environment.

## Planned (not implemented)

- A shared store (e.g. Redis) for rate limits if the API runs on more than one instance.
- Per-tenant RLS policies (see above).

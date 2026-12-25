# Data portability and workspace deletion

## Export

Owners can download their data at any time (Settings → Data & privacy, or the API):

| Export | Endpoint |
|---|---|
| Transactions (filters: date range, kind, archived) | `GET /api/v1/exports/transactions.csv` |
| A setup list (categories, products, services, clients, projects, sales-channels, tax-rates, recurring-templates) | `GET /api/v1/exports/{list}.csv` |
| Everything (profile as JSON + every list + all transactions, archived included) | `GET /api/v1/exports/full.zip` |

CSV files are UTF-8 with a BOM (Excel opens Urdu text correctly). Cells that a spreadsheet would
run as a formula (starting with `=`, `+`, `-`, `@`) are prefixed with `'`. Every export writes an
audit event (`entity_type = export`).

## Deleting a workspace

1. **Request.** The owner asks on the Data & privacy page, typing the business name to confirm
   (`POST /api/v1/privacy/deletion-request`). An audit event is written. A full export is offered
   first.
2. **Cooling-off: 7 days.** The owner can cancel at any time
   (`POST /api/v1/privacy/deletion-request/cancel`). The app keeps working meanwhile.
3. **Deletion, by the super admin**, once the 7 days are over:

   ```powershell
   .\.venv\Scripts\python -m scripts.delete_workspace --list
   .\.venv\Scripts\python -m scripts.delete_workspace --business-id <uuid> --yes
   ```

   This deletes, in one database transaction, every record of the business: transactions,
   attachments (rows), recurring templates, imports, mapping templates, quick-entry logs, audit
   events, setup lists, categories, the profile and the business itself. Then the attachment files
   are deleted from storage. The script refuses while the cooling-off period is still running.

**Not deleted:** the owner's ProfitPal account and Supabase sign-in (they are not business data;
the person can start a new business). To remove those too, delete the user in Supabase
(Authentication → Users) and the `users` row.

**Backups:** Supabase keeps database backups for its retention period (7 days on the Pro plan);
deleted data disappears from them when they expire.

## Sign-in history and activity

- Each sign-in is recorded with its time, method (password, OTP, ...), IP address and browser
  (`login_events`), for security review by platform staff. Kept 180 days:
  `python -m scripts.prune_activity` (run daily) deletes older rows.
- The days an account used ProfitPal (`user_activity_days`, a date only) and the last sign-in and
  last request times on the account, for the admin overview's active-user counts.
- Both are deleted with the account. Staff opening an account's activity is recorded in the audit
  log (`user_activity_viewed`).

## Support requests and staff notes

- Support tickets and their messages are kept with the account and deleted with it. Staff notes
  about a customer (`customer_notes`) are internal, never shown to the customer, and deleted with
  the account.

## Billing

- Payments, invoices and subscription history are kept with the business and deleted with it.
- No card numbers or security codes are ever received or stored: payment methods are kept as brand,
  last four digits and expiry, as the payment provider reports them.
- Webhook events from payment providers are stored for retries and audit, with card-number-like
  fields removed.

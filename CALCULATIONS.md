# Calculations (engine version 1.2)

Every number ProfitPal shows comes from the calculation engine in `app/engine/`. The engine is a
set of pure functions: it gets plain inputs (transactions, products, settings), returns results,
and never reads the database or the network. The same inputs always give the same outputs.

Each result carries: the metric key, a plain-language definition, a formula id and the formula in
words, the value, the basis (sales date, invoiced date or cash), the inputs used, what was
included and what was left out (with the reason), warnings, and `calcVersion`. When a formula or
rule below changes, `CALC_VERSION` in `app/engine/version.py` changes with it.

## What counts

- Only **posted, not archived** transactions. Drafts never count (they are listed as a
  data-quality issue instead).
- **Period**: a transaction belongs to the period of its date (`occurredOn`). This is the sales
  date in product mode and the invoiced date in service mode; the label says which. Cash figures
  use the payment date instead (see Cash).
- **Amounts are what was actually paid or received**, including any tax. When a transaction has a
  tax line, the tax inside it is `amount × rate ÷ (100 + rate)` and the rest is the amount
  excluding tax. Profit figures use amounts **excluding tax**; tax goes to the tax metrics. A tax
  line never adds tax on top.
- **Currency**: everything is in the business's base currency. An amount in another currency
  counts only with an exchange rate (`base = amount × rate`); without one it is left out and the
  result says so. (Transactions are base currency only today, so this is a guard for later.)

## What each cost is: category roles

Every category has an optional **role**; costs also have a **behaviour** (fixed or variable).

| Role | Effect |
|---|---|
| *(none)* | Income: a sale. Cost of sales: COGS. Expense: an operating expense. |
| `refund`, `discount` | Reduce revenue (never a cost). Recorded as money out. A discount never moves cash. |
| `other_income` | Not revenue; added below operating profit (profit before tax). |
| `payment_fee`, `shipping`, `packaging`, `marketing`, `rent`, `salaries`, `utilities` | A cost of its kind; also reported on its own line. |
| `depreciation` | Operating expense, added back for EBITDA. Never moves cash. |
| `interest` | Below operating profit. |
| `income_tax` | Below profit before tax. |
| `tax_payment`, `loan_repayment`, `equipment`, `owner_drawings` | **Not a cost.** Cash only, listed as excluded with the reason. |
| `uncategorised` | An operating expense, counted towards the uncategorised share. |

Behaviour, when not set: cost of sales, `payment_fee`, `shipping` and `packaging` are variable;
other expenses are fixed.

## Formula decisions (each item is deducted once)

These resolve the ambiguities in the metric library (Appendix A).

1. **Net revenue** = sales (excl. tax) − discounts − refunds (both excl. tax). Sales tax is never
   in it, so it is not deducted again. **Payment fees are not deducted from revenue**; they are a
   cost (variable), so they appear once, in costs. The master per-unit formula therefore uses net
   revenue and does not subtract fees or returns a second time.
2. **Gross sales** = sales excluding tax, before discounts and refunds.
3. **COGS (business)** = cost-of-sales transactions in the period (what was recorded).
   **COGS (product)** = units sold × the product's unit cost (standard cost). Both are labelled.
   Inventory changes (opening/closing stock) are a later release.
4. **Operating expenses** = expenses, excluding interest, income tax and the not-a-cost roles.
5. **Gross profit** = net revenue − COGS. **Operating profit** = gross profit − operating expenses.
   **EBITDA** = operating profit + depreciation. **Profit before tax** = operating profit −
   interest + other income. **Net profit** = profit before tax − income tax.
6. **Net profit is an estimate** until the data-quality checks pass (below).
7. **Variable costs** = costs with behaviour variable; **fixed costs** = the other operating costs
   (interest and income tax are neither). **Contribution** = net revenue − variable costs.
   **Contribution ratio** = contribution ÷ net revenue.
8. **Break-even revenue** = fixed costs ÷ contribution ratio. **Break-even units** = fixed costs ÷
   contribution per unit. **Margin of safety** = net revenue − break-even revenue.
9. **Orders**: each sale transaction is one order. **AOV** = net revenue ÷ orders.
   **Units sold** = the quantities on sales; returned units = quantities on refunds.
10. **Overhead allocation** to products, clients and projects: fixed costs × that item's share of
    net revenue. The basis is shown with each figure.
11. **Product margin %** = (selling price − unit cost) ÷ selling price; **markup %** = (selling
    price − unit cost) ÷ unit cost; **target price** = unit cost ÷ (1 − target margin). When a
    product has no selling price, the average net price of its sales in the period is used.
12. **Tax**: sales tax collected = tax inside sales − tax inside refunds and discounts; input tax =
    tax inside costs (including equipment); net tax payable = collected − input. Effective tax
    rate = income tax ÷ profit before tax. Tax as % of revenue = (tax payments + income tax) ÷
    net revenue. This is arithmetic on the rates you entered, not tax advice.
13. **Service metrics**: revenue per client; top-client share = largest client's net revenue ÷
    net revenue; project margin = (project revenue − costs linked to the project) ÷ project
    revenue; effective hourly rate = revenue of hourly services ÷ hours (their quantity); days to
    get paid (DSO) = receivables ÷ net revenue × days in the period.

## Cash

- A paid transaction moves cash on its **payment date**: the date it was marked paid, or its own
  date when it was paid from the start. A partial payment moves only the paid part.
- **Cash in** = sales and other income received. **Cash out** = costs paid, including not-a-cost
  roles, plus refunds. Discounts and depreciation never move cash (nor are they owed).
- **Cash balance** = opening balance + cash movement from the opening balance date (inclusive) to
  the end of the period. Without an opening balance it is "not available".
- **Receivables / payables** = what is still owed (amount − paid part) on transactions dated up to
  the end of the period; **overdue** when the due date has passed (business's today).

## Profit by item (products, services, clients, projects, channels) — version 1.1

The same lines and rules as the business figures, split by what each transaction is linked to.
Every figure in an item's breakdown is either a total of linked transactions (it carries the
transaction filters that list exactly those records) or a setting (a cost component, a price, the
overhead rule). Nothing is estimated silently.

- **Revenue** of an item = its linked sales − its linked discounts and refunds (excl. tax).
- **Direct costs** = operating costs linked to the item. For **products**, cost of sales is the
  **standard cost**: units sold × the product's cost components (materials, labour, packaging, …).
  Plain recorded cost of sales (no role, e.g. stock purchases) linked to a product is shown as
  left out ("the standard cost is used instead") so it is never counted twice. Cost-of-sales
  lines with a role (fees, shipping, packaging) remain the product's own direct costs.
- **Contribution** = revenue − direct costs.
- **A client** owns its own transactions and those of its projects.
- **Sales orders** post one sale per line (with product, quantity and channel), a discount per
  discounted line, and shipping charged, shipping cost and the platform fee **shared over the
  order's products by line value** (rounded to the currency; the last share takes the rounding
  difference, so the parts add up exactly). So each product's margin includes its own shipping
  and fees. Line totals are quantity × unit price rounded half up to the currency.
- **Planned margin** (products) = selling price − cost components, and after each channel's usual
  fee (percent of price + fixed per order, assuming one unit per order). It is labelled as from
  settings; actual margins come from records.

### Overhead allocation

- **Pool** = fixed operating costs of the period **not linked** to any item of the rule's target
  (for products, cost-of-sales costs are never in the pool), optionally only chosen categories.
- **Rule** (one per business; default: revenue share to products, or to projects in service mode):
  - revenue: item revenue ÷ business net revenue;
  - hours: item hours ÷ all hours sold (quantities on hourly-service sales); not for products;
  - headcount: project headcount ÷ all projects' headcount; projects only;
  - manual: a percentage per item (at most 100% in total).
  Shares use the business total as the base, so revenue or hours not linked to any item leave
  part of the pool **unallocated** — it stays visible, never spread silently.
- Allocated overhead always shows the rule in words. Channels and dimensions other than the
  target carry no overhead and say so.
- **Reconciliation**: the profits of all target items + these lines = operating profit:
  revenue not linked to any item; (products) standard cost − recorded cost of sales; costs not
  linked and not in the pool (e.g. unlinked variable costs such as general ads); overhead not
  allocated.

## Drill-downs and trends — version 1.2

- **Drill-down**: every headline metric carries transaction filters that list exactly its
  records: the categories of the lines it used, posted only, plus its date rule — the sale or
  invoice date for profit figures, the payment date for cash figures, and "still owed on the
  period end" for receivables and payables. Clicking a number shows those transactions.
- **Trends**: the same figures per week (Monday to Sunday) or month. Buckets are back-to-back
  ranges of the business's local calendar dates, cut at the start and end of the chosen range,
  so every day belongs to exactly one bucket and the buckets add up exactly to the period total.
  Dates are stored as local dates, so changing the time zone moves only "today", never which
  bucket a transaction falls in.

## Data quality and the "estimate" label

| Check | Passes when |
|---|---|
| Uncategorised share | `uncategorised` costs are under 10% of all costs in the period |
| Duplicates | no open possible-duplicate flags in the period |
| Drafts | no drafts waiting to be confirmed |
| Cash checked | a cash balance check exists within 31 days of the period end and differs from the calculated balance by at most 1% |

Net profit (and net margin, net profit per unit) are labelled **estimate** unless all pass. The
banner shows when uncategorised share ≥ 10% or duplicates ≥ 5% of the period's amounts.

## Rounding policy

- All arithmetic is in Python `Decimal` at full precision (28 significant digits); nothing is
  rounded in the middle of a calculation.
- Only the final value of each metric (and each displayed input) is rounded: money to the
  currency's decimals, percentages to 1 decimal, ratios to 2 decimals, units and hours to
  3 decimals, days to whole days. Halves round **up** (away from zero, `ROUND_HALF_UP`).
- Division by zero (or by a negative base where the result has no meaning, such as a break-even
  with costs rising faster than sales) never gives 0 or infinity: the value is **not available**
  with the reason.

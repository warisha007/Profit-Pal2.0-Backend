"""A printable invoice as one self-contained HTML page (print it to save a PDF)."""

# ruff: noqa: E501 - the page template is easier to read on long lines
import html
from decimal import Decimal

from app.modules.billing.models import Invoice, InvoiceStatus
from app.shared.money import format_amount


def render(invoice: Invoice, business_name: str, country: str) -> str:
    e = html.escape

    def money(amount: Decimal | str) -> str:
        return format_amount(Decimal(str(amount)), invoice.currency)

    rows = "".join(
        f"<tr><td>{e(str(line['description']))}</td><td class=n>{e(str(line['quantity']))}</td>"
        f"<td class=n>{e(money(line['amount']))}</td></tr>"
        for line in invoice.lines
    )
    discount = ""
    if invoice.discount:
        label = f"Discount ({e(invoice.coupon_code)})" if invoice.coupon_code else "Discount"
        discount = (
            f"<tr><td colspan=2>{label}</td><td class=n>-{e(money(invoice.discount))}</td></tr>"
        )
    status_class = "paid" if invoice.status is InvoiceStatus.PAID else "open"
    due = f" &middot; Due {invoice.due_on.isoformat()}" if invoice.due_on else ""
    period = (
        f"<p>Service period: {invoice.period_start} to {invoice.period_end}</p>"
        if invoice.period_start and invoice.period_end
        else ""
    )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<title>Invoice {invoice.number}</title>
<style>body{{font:14px system-ui,sans-serif;color:#0F2A20;max-width:720px;margin:2rem auto;padding:0 1rem}}
h1{{margin:0}}table{{width:100%;border-collapse:collapse;margin-top:1.5rem}}td,th{{padding:.5rem;border-bottom:1px solid #ddd;text-align:left}}
.n{{text-align:right}}.paid{{color:#1F5C45;font-weight:600}}.open{{color:#B91C1C;font-weight:600}}</style>
<h1>Invoice #{invoice.number}</h1>
<p><span class={status_class}>{e(invoice.status.value.upper())}</span> &middot; Issued {invoice.issued_on.isoformat()}{due}</p>
<p><b>ProfitPal</b><br>Billed to: {e(business_name)} ({e(country)})</p>
<table><tr><th>Description</th><th class=n>Qty</th><th class=n>Amount</th></tr>{rows}{discount}
<tr><th colspan=2>Total</th><th class=n>{e(invoice.currency)} {e(money(invoice.total))}</th></tr></table>
{period}
<p style="color:#666">No card details are stored by ProfitPal. Print this page to save it as a PDF.</p></html>"""

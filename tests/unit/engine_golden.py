"""Golden datasets for the calculation engine. Every expected value was worked out by hand (the
working is in the comments) and every Release A metric appears in every scenario."""

import uuid
from datetime import date
from decimal import Decimal as D  # noqa: N817
from typing import Any

from app.engine.models import (
    EngineInput,
    Kind,
    Line,
    Mode,
    Named,
    Payment,
    Product,
    Project,
    Role,
    Service,
)

NOV_FROM, NOV_TO, TODAY = date(2026, 11, 1), date(2026, 11, 30), date(2026, 11, 29)
P_ID = uuid.UUID(int=1)
CLIENT_A, CLIENT_B, PROJECT_X, HOURLY = (uuid.UUID(int=n) for n in (11, 12, 21, 31))


def line(kind: Kind, amount: str, category: str, day: int = 5, **fields: Any) -> Line:
    occurred = fields.pop("occurred_on", date(2026, 11, day))
    return Line(
        id=uuid.uuid4(),
        kind=kind,
        amount=D(amount),
        category=category,
        currency=fields.pop("currency", "PKR"),
        occurred_on=occurred,
        **fields,
    )


def engine_input(lines: list[Line], **fields: Any) -> EngineInput:
    return EngineInput(
        currency="PKR",
        currency_decimals=2,
        mode=fields.pop("mode", Mode.PRODUCT),
        date_from=NOV_FROM,
        date_to=NOV_TO,
        today=TODAY,
        lines=lines,
        **fields,
    )


INC, COS, EXP = Kind.INCOME, Kind.COST_OF_SALES, Kind.EXPENSE
NA = None  # not available

# --- 1. Nothing recorded ---------------------------------------------------------------------
ZERO = (
    engine_input([]),
    {
        "gross_sales": "0.00",
        "discounts": "0.00",
        "refunds": "0.00",
        "net_revenue": "0.00",
        "orders": "0",
        "aov": NA,
        "units_sold": "0.000",
        "revenue_per_unit": NA,
        "refund_rate": NA,
        "return_rate": NA,
        "cogs": "0.00",
        "cogs_per_unit": NA,
        "operating_expenses": "0.00",
        "variable_costs": "0.00",
        "fixed_costs": "0.00",
        "rent": "0.00",
        "salaries": "0.00",
        "opex_ratio": NA,
        "rent_pct_revenue": NA,
        "salary_pct_revenue": NA,
        "gross_profit": "0.00",
        "gross_margin": NA,
        "contribution": "0.00",
        "contribution_margin": NA,
        "operating_profit": "0.00",
        "operating_margin": NA,
        "ebitda": "0.00",
        "other_income": "0.00",
        "profit_before_tax": "0.00",
        "income_tax": "0.00",
        "net_profit": "0.00",
        "net_margin": NA,
        "net_profit_per_unit": NA,
        "contribution_ratio": NA,
        "break_even_revenue": NA,
        "break_even_units": NA,
        "margin_of_safety": NA,
        "margin_of_safety_pct": NA,
        "sales_tax_collected": "0.00",
        "input_tax": "0.00",
        "net_tax_payable": "0.00",
        "tax_pct_revenue": NA,
        "effective_tax_rate": NA,
        "cash_in": "0.00",
        "cash_out": "0.00",
        "net_cash_movement": "0.00",
        "cash_balance": NA,
        "receivables": "0.00",
        "receivables_overdue": "0.00",
        "payables": "0.00",
        "top_client_share": NA,
        "effective_hourly_rate": NA,
        "dso": NA,
    },
)

# --- 2. A product month: tax-inclusive sale, refund, discount, every cost role ----------------
PRODUCT_MONTH = (
    engine_input(
        [
            # 11,800 incl. 18% GST -> 10,000 + 1,800 tax; 10 units
            line(INC, "11800", "Product sales", tax_rate=D(18), quantity=D(10), product_id=P_ID),
            # 5,000 unpaid, due 20 Nov (overdue on 29 Nov); 5 units
            line(
                INC,
                "5000",
                "Product sales",
                day=10,
                quantity=D(5),
                product_id=P_ID,
                payment=Payment.UNPAID,
                due_on=date(2026, 11, 20),
            ),
            # refund 1,180 incl. 18% -> 1,000 + 180 tax; 1 unit back
            line(
                EXP,
                "1180",
                "Refunds given",
                role=Role.REFUND,
                tax_rate=D(18),
                quantity=D(1),
                product_id=P_ID,
            ),
            line(EXP, "500", "Discounts given", role=Role.DISCOUNT, product_id=P_ID),
            line(COS, "4000", "Stock"),
            line(EXP, "600", "Shipping", role=Role.SHIPPING, product_id=P_ID),
            line(EXP, "3000", "Rent", role=Role.RENT),
            line(EXP, "2000", "Salaries", role=Role.SALARIES, payment=Payment.UNPAID),
            line(EXP, "100", "Interest", role=Role.INTEREST),
            line(EXP, "200", "Income tax", role=Role.INCOME_TAX),
            line(EXP, "10000", "Laptop", role=Role.EQUIPMENT),
            line(INC, "300", "Other income", role=Role.OTHER_INCOME),
            line(EXP, "150", "Depreciation", role=Role.DEPRECIATION),
        ],
        products=[Product(id=P_ID, name="Mug", unit_cost=D(300), selling_price=D(1000))],
        opening_cash=D(20000),
        opening_date=NOV_FROM,
    ),
    {
        # gross 10,000 + 5,000; net 15,000 - 500 - 1,000
        "gross_sales": "15000.00",
        "discounts": "500.00",
        "refunds": "1000.00",
        "net_revenue": "13500.00",
        "orders": "2",
        "aov": "6750.00",
        "units_sold": "15.000",
        "revenue_per_unit": "900.00",
        "refund_rate": "6.7",  # 1,000 / 15,000
        "return_rate": "6.7",  # 1 / 15
        "cogs": "4000.00",
        "cogs_per_unit": "266.67",  # 4,000 / 15
        "operating_expenses": "5750.00",  # 600 + 3,000 + 2,000 + 150
        "variable_costs": "4600.00",  # 4,000 + 600 shipping
        "fixed_costs": "5150.00",  # 3,000 + 2,000 + 150
        "rent": "3000.00",
        "salaries": "2000.00",
        "opex_ratio": "42.6",
        "rent_pct_revenue": "22.2",
        "salary_pct_revenue": "14.8",
        "gross_profit": "9500.00",
        "gross_margin": "70.4",
        "contribution": "8900.00",
        "contribution_margin": "65.9",
        "operating_profit": "3750.00",
        "operating_margin": "27.8",
        "ebitda": "3900.00",
        "other_income": "300.00",
        "profit_before_tax": "3950.00",  # 3,750 - 100 + 300
        "income_tax": "200.00",
        "net_profit": "3750.00",
        "net_margin": "27.8",
        "net_profit_per_unit": "250.00",
        "contribution_ratio": "0.66",  # 8,900 / 13,500
        "break_even_revenue": "7811.80",  # 5,150 x 13,500 / 8,900 = 7,811.797...
        "break_even_units": "8.680",  # 5,150 x 15 / 8,900 = 8.6797...
        "margin_of_safety": "5688.20",
        "margin_of_safety_pct": "42.1",
        "sales_tax_collected": "1620.00",  # 1,800 - 180
        "input_tax": "0.00",
        "net_tax_payable": "1620.00",
        "tax_pct_revenue": "1.5",  # 200 / 13,500
        "effective_tax_rate": "5.1",  # 200 / 3,950
        "cash_in": "12100.00",  # 11,800 + 300
        "cash_out": "19080.00",  # 1,180 + 4,000 + 600 + 3,000 + 100 + 200 + 10,000
        "net_cash_movement": "-6980.00",
        "cash_balance": "13020.00",
        "receivables": "5000.00",
        "receivables_overdue": "5000.00",
        "payables": "2000.00",
        "top_client_share": NA,
        "effective_hourly_rate": NA,
        "dso": "11",  # 5,000 / 13,500 x 30 = 11.1
    },
)
PRODUCT_ROW = {
    "item_units": "15.000",
    "item_net_revenue": "13500.00",  # 10,000 + 5,000 - 1,000 refund - 500 discount
    "item_revenue_share": "100.0",
    "item_cogs": "4500.00",  # standard: 15 x 300 (recorded 4,000 stock is not linked)
    "item_direct_costs": "5100.00",  # 4,500 + 600 linked shipping
    "item_contribution": "8400.00",
    "item_contribution_margin": "62.2",  # 8,400 / 13,500
    "item_margin": "70.0",  # planned: (1,000 - 300) / 1,000
    "item_markup": "233.3",  # 700 / 300
    "item_target_price": "428.57",  # 300 / 0.7
    # pool = unlinked fixed costs: rent 3,000 + salaries 2,000 + depreciation 150; share 100%
    "item_overhead": "5150.00",
    "item_profit": "3250.00",
    "item_profit_margin": "24.1",  # 3,250 / 13,500
    "item_net_profit_per_unit": "216.67",  # 3,250 / 15
}
# Operating profit 3,750 = product profit 3,250 + (standard 4,500 - recorded COGS 4,000)
PRODUCT_RECONCILIATION = ["0.00", "500.00", "0.00", "0.00"]

# --- 3. Negative: refunds larger than sales, a loss --------------------------------------------
NEGATIVE = (
    engine_input(
        [
            line(INC, "1000", "Sales", quantity=D(1)),
            line(EXP, "1500", "Refunds given", role=Role.REFUND),
            line(EXP, "2000", "Rent", role=Role.RENT),
        ]
    ),
    {
        "gross_sales": "1000.00",
        "discounts": "0.00",
        "refunds": "1500.00",
        "net_revenue": "-500.00",
        "orders": "1",
        "aov": "-500.00",
        "units_sold": "1.000",
        "revenue_per_unit": "-500.00",
        "refund_rate": "150.0",
        "return_rate": "0.0",
        "cogs": "0.00",
        "cogs_per_unit": "0.00",
        "operating_expenses": "2000.00",
        "variable_costs": "0.00",
        "fixed_costs": "2000.00",
        "rent": "2000.00",
        "salaries": "0.00",
        "opex_ratio": NA,
        "rent_pct_revenue": NA,
        "salary_pct_revenue": NA,
        "gross_profit": "-500.00",
        "gross_margin": NA,
        "contribution": "-500.00",
        "contribution_margin": NA,
        "operating_profit": "-2500.00",
        "operating_margin": NA,
        "ebitda": "-2500.00",
        "other_income": "0.00",
        "profit_before_tax": "-2500.00",
        "income_tax": "0.00",
        "net_profit": "-2500.00",
        "net_margin": NA,
        "net_profit_per_unit": "-2500.00",
        "contribution_ratio": NA,
        "break_even_revenue": NA,
        "break_even_units": NA,
        "margin_of_safety": NA,
        "margin_of_safety_pct": NA,
        "sales_tax_collected": "0.00",
        "input_tax": "0.00",
        "net_tax_payable": "0.00",
        "tax_pct_revenue": NA,
        "effective_tax_rate": NA,
        "cash_in": "1000.00",
        "cash_out": "3500.00",
        "net_cash_movement": "-2500.00",
        "cash_balance": NA,
        "receivables": "0.00",
        "receivables_overdue": "0.00",
        "payables": "0.00",
        "top_client_share": NA,
        "effective_hourly_rate": NA,
        "dso": NA,
    },
)

# --- 4. Service mode: partial payments, a sale paid a month later, clients and a project ------
SERVICE_PARTIAL = (
    engine_input(
        [
            # 20 hours, part-paid 4,000 on 15 Nov, due 10 Dec (not overdue)
            line(
                INC,
                "10000",
                "Service revenue",
                day=2,
                quantity=D(20),
                service_id=HOURLY,
                client_id=CLIENT_A,
                project_id=PROJECT_X,
                payment=Payment.PARTIAL,
                amount_paid=D(4000),
                paid_on=date(2026, 11, 15),
                due_on=date(2026, 12, 10),
            ),
            # unpaid, due 15 Nov: overdue
            line(
                INC,
                "6000",
                "Service revenue",
                client_id=CLIENT_B,
                payment=Payment.UNPAID,
                due_on=date(2026, 11, 15),
            ),
            line(
                COS,
                "3000",
                "Contractors",
                day=3,
                project_id=PROJECT_X,
                payment=Payment.PARTIAL,
                amount_paid=D(1000),
            ),
            line(EXP, "500", "Software"),
            # October revenue, paid 10 Nov: cash in November only
            line(
                INC,
                "2000",
                "Service revenue",
                occurred_on=date(2026, 10, 20),
                client_id=CLIENT_B,
                paid_on=date(2026, 11, 10),
            ),
        ],
        mode=Mode.SERVICE,
        services=[Service(id=HOURLY, name="Consulting", hourly=True)],
        clients=[Named(id=CLIENT_A, name="Acme"), Named(id=CLIENT_B, name="Beta")],
        projects=[Project(id=PROJECT_X, name="Website", client_id=CLIENT_A)],
        opening_cash=D(1000),
        opening_date=date(2026, 10, 1),
    ),
    {
        "gross_sales": "16000.00",
        "discounts": "0.00",
        "refunds": "0.00",
        "net_revenue": "16000.00",
        "orders": "2",
        "aov": "8000.00",
        "units_sold": "20.000",  # the 6,000 sale has no quantity (warned)
        "revenue_per_unit": "800.00",
        "refund_rate": "0.0",
        "return_rate": "0.0",
        "cogs": "3000.00",
        "cogs_per_unit": "150.00",
        "operating_expenses": "500.00",
        "variable_costs": "3000.00",
        "fixed_costs": "500.00",
        "rent": "0.00",
        "salaries": "0.00",
        "opex_ratio": "3.1",  # 3.125 -> 3.1
        "rent_pct_revenue": "0.0",
        "salary_pct_revenue": "0.0",
        "gross_profit": "13000.00",
        "gross_margin": "81.3",  # 81.25 rounds half up
        "contribution": "13000.00",
        "contribution_margin": "81.3",
        "operating_profit": "12500.00",
        "operating_margin": "78.1",
        "ebitda": "12500.00",
        "other_income": "0.00",
        "profit_before_tax": "12500.00",
        "income_tax": "0.00",
        "net_profit": "12500.00",
        "net_margin": "78.1",
        "net_profit_per_unit": "625.00",
        "contribution_ratio": "0.81",  # 0.8125
        "break_even_revenue": "615.38",  # 500 / 0.8125
        "break_even_units": "0.769",  # 500 / 650
        "margin_of_safety": "15384.62",
        "margin_of_safety_pct": "96.2",
        "sales_tax_collected": "0.00",
        "input_tax": "0.00",
        "net_tax_payable": "0.00",
        "tax_pct_revenue": "0.0",
        "effective_tax_rate": "0.0",
        "cash_in": "6000.00",  # 4,000 part payment + 2,000 October sale
        "cash_out": "1500.00",  # 1,000 part payment + 500
        "net_cash_movement": "4500.00",
        "cash_balance": "5500.00",  # 1,000 + 4,500
        "receivables": "12000.00",  # 6,000 + 6,000
        "receivables_overdue": "6000.00",
        "payables": "2000.00",
        "top_client_share": "62.5",  # Acme 10,000 / 16,000
        "effective_hourly_rate": "500.00",  # 10,000 / 20 hours
        "dso": "23",  # 12,000 / 16,000 x 30 = 22.5, half up
    },
)
# Overhead goes to projects (default in service mode), so clients carry none.
CLIENT_ROWS = {
    "Acme": {  # the project's 3,000 contractor cost rolls up to its client
        "item_net_revenue": "10000.00",
        "item_revenue_share": "62.5",
        "item_direct_costs": "3000.00",
        "item_contribution": "7000.00",
        "item_contribution_margin": "70.0",
        "item_overhead": "0.00",
        "item_profit": "7000.00",
        "item_profit_margin": "70.0",
        "item_hours": "20.000",
    },
    "Beta": {
        "item_net_revenue": "6000.00",
        "item_revenue_share": "37.5",
        "item_direct_costs": "0.00",
        "item_contribution": "6000.00",
        "item_contribution_margin": "100.0",
        "item_overhead": "0.00",
        "item_profit": "6000.00",
        "item_profit_margin": "100.0",
        "item_hours": "0.000",
    },
}
PROJECT_ROW = {
    "item_net_revenue": "10000.00",
    "item_revenue_share": "62.5",
    "item_direct_costs": "3000.00",
    "item_contribution": "7000.00",
    "item_contribution_margin": "70.0",
    "item_overhead": "312.50",  # pool 500 (software) x 10,000 / 16,000
    "item_profit": "6687.50",
    "item_profit_margin": "66.9",  # 66.875
    "item_hours": "20.000",
}
# Operating profit 12,500 = project profit 6,687.50 + 6,000 unlinked revenue - 187.50 unallocated
SERVICE_RECONCILIATION = ["6000.00", "0.00", "-187.50"]

# --- 5. Multi-currency: one USD sale with a rate, one EUR sale without ------------------------
MULTI_CURRENCY = (
    engine_input(
        [
            line(INC, "100", "Sales", currency="USD", fx_rate=D(280), quantity=D(1)),  # 28,000
            line(INC, "50", "Sales", currency="EUR", quantity=D(1)),  # no rate: left out
            line(COS, "10000", "Stock"),
        ]
    ),
    {
        "gross_sales": "28000.00",
        "discounts": "0.00",
        "refunds": "0.00",
        "net_revenue": "28000.00",
        "orders": "1",
        "aov": "28000.00",
        "units_sold": "1.000",
        "revenue_per_unit": "28000.00",
        "refund_rate": "0.0",
        "return_rate": "0.0",
        "cogs": "10000.00",
        "cogs_per_unit": "10000.00",
        "operating_expenses": "0.00",
        "variable_costs": "10000.00",
        "fixed_costs": "0.00",
        "rent": "0.00",
        "salaries": "0.00",
        "opex_ratio": "0.0",
        "rent_pct_revenue": "0.0",
        "salary_pct_revenue": "0.0",
        "gross_profit": "18000.00",
        "gross_margin": "64.3",
        "contribution": "18000.00",
        "contribution_margin": "64.3",
        "operating_profit": "18000.00",
        "operating_margin": "64.3",
        "ebitda": "18000.00",
        "other_income": "0.00",
        "profit_before_tax": "18000.00",
        "income_tax": "0.00",
        "net_profit": "18000.00",
        "net_margin": "64.3",
        "net_profit_per_unit": "18000.00",
        "contribution_ratio": "0.64",
        "break_even_revenue": "0.00",
        "break_even_units": "0.000",
        "margin_of_safety": "28000.00",
        "margin_of_safety_pct": "100.0",
        "sales_tax_collected": "0.00",
        "input_tax": "0.00",
        "net_tax_payable": "0.00",
        "tax_pct_revenue": "0.0",
        "effective_tax_rate": "0.0",
        "cash_in": "28000.00",
        "cash_out": "10000.00",
        "net_cash_movement": "18000.00",
        "cash_balance": NA,
        "receivables": "0.00",
        "receivables_overdue": "0.00",
        "payables": "0.00",
        "top_client_share": NA,
        "effective_hourly_rate": NA,
        "dso": "0",
    },
)

SCENARIOS = {
    "zero": ZERO,
    "product_month": PRODUCT_MONTH,
    "negative": NEGATIVE,
    "service_partial": SERVICE_PARTIAL,
    "multi_currency": MULTI_CURRENCY,
}

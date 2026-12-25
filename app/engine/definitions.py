# ruff: noqa: E501, RUF001
"""The published definition of every metric: stable key, label, family, unit, formula id, the
formula in words and a plain-language definition. Keys and formula ids never change meaning; a
changed formula gets a new id and a new CALC_VERSION."""

from dataclasses import dataclass

from app.engine.models import Unit

M, P, R, C, Q, D = Unit.MONEY, Unit.PERCENT, Unit.RATIO, Unit.COUNT, Unit.QUANTITY, Unit.DAYS


@dataclass(frozen=True, slots=True)
class Spec:
    label: str
    family: str
    unit: Unit
    formula_id: str
    formula: str
    definition: str


def _spec(
    label: str, family: str, unit: Unit, formula: str, definition: str, fid: str = ""
) -> Spec:
    return Spec(label, family, unit, fid, formula, definition)


_RAW: dict[str, Spec] = {
    # Revenue and sales
    "gross_sales": _spec(
        "Gross sales",
        "revenue",
        M,
        "Sales excluding tax, before discounts and refunds",
        "Everything you sold in the period, without the tax inside it.",
    ),
    "discounts": _spec(
        "Discounts",
        "revenue",
        M,
        "Discount transactions excluding tax",
        "Discounts given on sales; they reduce revenue.",
    ),
    "refunds": _spec(
        "Refunds",
        "revenue",
        M,
        "Refund transactions excluding tax",
        "Money given back to customers; it reduces revenue.",
    ),
    "net_revenue": _spec(
        "Net revenue",
        "revenue",
        M,
        "Gross sales − discounts − refunds",
        "What you earned from sales after discounts and refunds, without sales tax. Payment fees are a cost, not taken off here.",
    ),
    "orders": _spec(
        "Orders",
        "revenue",
        C,
        "Number of sale transactions",
        "Each sale transaction counts as one order.",
    ),
    "aov": _spec(
        "Average order value",
        "revenue",
        M,
        "Net revenue ÷ orders",
        "What an order brings in on average.",
    ),
    "units_sold": _spec(
        "Units sold",
        "revenue",
        Q,
        "Sum of quantities on sales",
        "How many units (or hours) were sold. Sales without a quantity are not counted.",
    ),
    "revenue_per_unit": _spec(
        "Revenue per unit",
        "revenue",
        M,
        "Net revenue ÷ units sold",
        "Average net revenue for each unit sold.",
    ),
    "refund_rate": _spec(
        "Refund rate",
        "revenue",
        P,
        "Refunds ÷ gross sales × 100",
        "Share of sales given back as refunds.",
    ),
    "return_rate": _spec(
        "Return rate",
        "revenue",
        P,
        "Returned units ÷ units sold × 100",
        "Share of units sold that came back (quantities on refunds).",
    ),
    # Costs
    "cogs": _spec(
        "Cost of sales (COGS)",
        "costs",
        M,
        "Cost-of-sales transactions excluding tax",
        "Costs directly tied to what you sold or delivered, as recorded. Opening and closing stock are not counted yet.",
    ),
    "cogs_per_unit": _spec(
        "COGS per unit",
        "costs",
        M,
        "COGS ÷ units sold",
        "Recorded cost of sales for each unit sold.",
    ),
    "operating_expenses": _spec(
        "Operating expenses",
        "costs",
        M,
        "Expenses excluding tax, interest, income tax and non-costs",
        "Costs of running the business that are not tied to one sale, such as rent, salaries and software.",
    ),
    "variable_costs": _spec(
        "Variable costs",
        "costs",
        M,
        "Costs marked variable, excluding tax",
        "Costs that rise and fall with sales.",
    ),
    "fixed_costs": _spec(
        "Fixed costs",
        "costs",
        M,
        "Operating costs marked fixed, excluding tax",
        "Costs you pay whatever you sell.",
    ),
    "rent": _spec("Rent", "costs", M, "Costs with role rent", "Rent paid for premises."),
    "salaries": _spec("Salaries", "costs", M, "Costs with role salaries", "Salaries and wages."),
    "opex_ratio": _spec(
        "Operating expense ratio",
        "costs",
        P,
        "Operating expenses ÷ net revenue × 100",
        "How much of revenue goes to running costs.",
    ),
    "rent_pct_revenue": _spec(
        "Rent as % of revenue",
        "costs",
        P,
        "Rent ÷ net revenue × 100",
        "Share of revenue spent on rent.",
    ),
    "salary_pct_revenue": _spec(
        "Salaries as % of revenue",
        "costs",
        P,
        "Salaries ÷ net revenue × 100",
        "Share of revenue spent on salaries.",
    ),
    # Profit
    "gross_profit": _spec(
        "Gross profit",
        "profit",
        M,
        "Net revenue − COGS",
        "What is left from sales after the direct costs of what you sold.",
    ),
    "gross_margin": _spec(
        "Gross margin",
        "profit",
        P,
        "Gross profit ÷ net revenue × 100",
        "Gross profit as a share of revenue.",
    ),
    "contribution": _spec(
        "Contribution",
        "profit",
        M,
        "Net revenue − variable costs",
        "What sales leave to pay fixed costs and make a profit.",
    ),
    "contribution_margin": _spec(
        "Contribution margin",
        "profit",
        P,
        "Contribution ÷ net revenue × 100",
        "Contribution as a share of revenue.",
    ),
    "operating_profit": _spec(
        "Operating profit",
        "profit",
        M,
        "Gross profit − operating expenses",
        "Profit from running the business, before interest and tax.",
    ),
    "operating_margin": _spec(
        "Operating margin",
        "profit",
        P,
        "Operating profit ÷ net revenue × 100",
        "Operating profit as a share of revenue.",
    ),
    "ebitda": _spec(
        "EBITDA",
        "profit",
        M,
        "Operating profit + depreciation",
        "Operating profit before depreciation.",
    ),
    "other_income": _spec(
        "Other income",
        "profit",
        M,
        "Other-income transactions excluding tax",
        "Income that is not from sales, such as interest received.",
    ),
    "profit_before_tax": _spec(
        "Profit before tax",
        "profit",
        M,
        "Operating profit − interest + other income",
        "Profit before income tax.",
    ),
    "income_tax": _spec(
        "Income tax",
        "profit",
        M,
        "Costs with role income tax",
        "Income tax recorded in the period.",
    ),
    "net_profit": _spec(
        "Net profit",
        "profit",
        M,
        "Profit before tax − income tax",
        "What the business made after all costs and income tax. An estimate until your data passes the checks.",
    ),
    "net_margin": _spec(
        "Net margin",
        "profit",
        P,
        "Net profit ÷ net revenue × 100",
        "Net profit as a share of revenue.",
    ),
    "net_profit_per_unit": _spec(
        "Net profit per unit",
        "profit",
        M,
        "Net profit ÷ units sold",
        "Net profit for each unit sold.",
    ),
    # Break-even
    "contribution_ratio": _spec(
        "Contribution ratio",
        "break_even",
        R,
        "Contribution ÷ net revenue",
        "How much of each 1 of revenue is left after variable costs.",
    ),
    "break_even_revenue": _spec(
        "Break-even revenue",
        "break_even",
        M,
        "Fixed costs ÷ contribution ratio",
        "Revenue needed to cover all costs, with no profit or loss.",
    ),
    "break_even_units": _spec(
        "Break-even units",
        "break_even",
        Q,
        "Fixed costs ÷ contribution per unit",
        "Units needed to cover all costs.",
    ),
    "margin_of_safety": _spec(
        "Margin of safety",
        "break_even",
        M,
        "Net revenue − break-even revenue",
        "How far revenue can fall before you make a loss.",
    ),
    "margin_of_safety_pct": _spec(
        "Margin of safety %",
        "break_even",
        P,
        "Margin of safety ÷ net revenue × 100",
        "Margin of safety as a share of revenue.",
    ),
    # Tax
    "sales_tax_collected": _spec(
        "Sales tax collected",
        "tax",
        M,
        "Tax inside sales − tax inside refunds and discounts",
        "Sales tax (e.g. GST/VAT) included in what customers paid, from your tax lines.",
    ),
    "input_tax": _spec(
        "Input tax",
        "tax",
        M,
        "Tax inside costs",
        "Tax included in what you paid suppliers, from your tax lines.",
    ),
    "net_tax_payable": _spec(
        "Net tax payable",
        "tax",
        M,
        "Sales tax collected − input tax",
        "Sales tax collected minus tax paid on purchases. Arithmetic on your rates, not tax advice.",
    ),
    "tax_pct_revenue": _spec(
        "Tax as % of revenue",
        "tax",
        P,
        "(Tax payments + income tax) ÷ net revenue × 100",
        "Tax paid as a share of revenue.",
    ),
    "effective_tax_rate": _spec(
        "Effective tax rate",
        "tax",
        P,
        "Income tax ÷ profit before tax × 100",
        "Income tax as a share of profit before tax.",
    ),
    # Cash
    "cash_in": _spec(
        "Cash in",
        "cash",
        M,
        "Payments received in the period",
        "Money that actually came in, by payment date.",
    ),
    "cash_out": _spec(
        "Cash out",
        "cash",
        M,
        "Payments made in the period, including non-costs and refunds",
        "Money that actually went out, by payment date.",
    ),
    "net_cash_movement": _spec(
        "Net cash movement",
        "cash",
        M,
        "Cash in − cash out",
        "Change in cash over the period. Not the same as profit.",
    ),
    "cash_balance": _spec(
        "Cash balance",
        "cash",
        M,
        "Opening balance + cash movement since the opening date",
        "Cash you should have at the end of the period.",
    ),
    "receivables": _spec(
        "Receivables",
        "cash",
        M,
        "Unpaid part of sales dated up to the period end",
        "Money customers still owe you.",
    ),
    "receivables_overdue": _spec(
        "Overdue receivables",
        "cash",
        M,
        "Receivables past their due date",
        "Money owed to you that is past its due date.",
    ),
    "payables": _spec(
        "Payables",
        "cash",
        M,
        "Unpaid part of costs dated up to the period end",
        "Money you still owe.",
    ),
    # Service (Appendix B)
    "top_client_share": _spec(
        "Top client share",
        "service",
        P,
        "Largest client's net revenue ÷ net revenue × 100",
        "How much depends on your biggest client.",
    ),
    "effective_hourly_rate": _spec(
        "Effective hourly rate",
        "service",
        M,
        "Revenue of hourly services ÷ hours",
        "What an hour of hourly work actually earned.",
    ),
    "dso": _spec(
        "Days to get paid",
        "service",
        D,
        "Receivables ÷ net revenue × days in period",
        "Average days customers take to pay (DSO).",
    ),
    # Per item (products, clients, projects)
    "item_net_revenue": _spec(
        "Net revenue",
        "item",
        M,
        "Its sales − its discounts and refunds, excluding tax",
        "Net revenue linked to this item.",
    ),
    "item_units": _spec(
        "Units sold", "item", Q, "Sum of quantities on its sales", "Units sold of this item."
    ),
    "item_cogs": _spec(
        "COGS (standard)",
        "item",
        M,
        "Units sold × the product's unit cost components",
        "Cost of the units sold, from the product's cost components (materials, labour, ...).",
    ),
    "item_contribution": _spec(
        "Contribution",
        "item",
        M,
        "Net revenue − direct costs",
        "What this item leaves to pay overheads.",
        "item_contribution.v2",
    ),
    "item_contribution_margin": _spec(
        "Contribution margin",
        "item",
        P,
        "Contribution ÷ net revenue × 100",
        "Contribution as a share of its revenue.",
    ),
    "item_hours": _spec(
        "Hours",
        "item",
        Q,
        "Sum of quantities on its hourly-service sales",
        "Hours sold for this item.",
    ),
    "item_margin": _spec(
        "Planned margin",
        "item",
        P,
        "(Price − unit cost) ÷ price × 100",
        "Profit share of the selling price.",
    ),
    "item_markup": _spec(
        "Markup",
        "item",
        P,
        "(Price − unit cost) ÷ unit cost × 100",
        "How much is added on top of cost.",
    ),
    "item_target_price": _spec(
        "Target price",
        "item",
        M,
        "Unit cost ÷ (1 − target margin)",
        "Price that gives your target margin.",
    ),
    "item_overhead": _spec(
        "Allocated overhead",
        "item",
        M,
        "Overhead pool × its share under the allocation rule",
        "Its share of the fixed costs not linked to any item, by the rule shown.",
        "item_overhead.v2",
    ),
    "item_net_profit_per_unit": _spec(
        "Net profit per unit",
        "item",
        M,
        "(Contribution − allocated overhead) ÷ units sold",
        "Profit for each unit after its share of overheads.",
    ),
    "item_revenue_share": _spec(
        "Share of revenue",
        "item",
        P,
        "Its net revenue ÷ net revenue × 100",
        "This item's share of revenue.",
    ),
    "item_direct_costs": _spec(
        "Direct costs",
        "item",
        M,
        "Costs linked to it (products: standard COGS + other linked costs), excluding tax",
        "Costs that belong to this item, each traceable to records or its cost settings.",
        "item_direct_costs.v2",
    ),
    "item_profit": _spec(
        "Profit",
        "item",
        M,
        "Net revenue − direct costs − allocated overhead",
        "Profit after its direct costs and its share of overheads.",
    ),
    "item_profit_margin": _spec(
        "Profit margin",
        "item",
        P,
        "Profit ÷ net revenue × 100",
        "Profit as a share of its revenue.",
    ),
}

SPECS: dict[str, Spec] = {
    key: Spec(s.label, s.family, s.unit, s.formula_id or f"{key}.v1", s.formula, s.definition)
    for key, s in _RAW.items()
}

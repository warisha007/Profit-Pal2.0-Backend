"""Default categories seeded when a business is created (or switches business type)."""

from app.modules.businesses.models import BusinessType
from app.modules.categories.models import CategoryKind, CategoryRole

_COMMON_EXPENSES = (
    "Rent",
    "Salaries & wages",
    "Marketing & advertising",
    "Utilities",
    "Software & subscriptions",
    "Bank & payment fees",
    "Office supplies",
    "Travel",
    "Taxes & licences",
    "Other expenses",
    "Refunds given",
    "Discounts given",
    "Interest",
    "Income tax",
    "Tax payments (GST/VAT)",
    "Loan repayments",
    "Equipment purchases",
    "Owner drawings",
    "Depreciation",
)

DEFAULT_CATEGORIES: dict[BusinessType, dict[CategoryKind, tuple[str, ...]]] = {
    BusinessType.PRODUCT: {
        CategoryKind.INCOME: ("Product sales", "Shipping charged to customers", "Other income"),
        CategoryKind.COST_OF_SALES: (
            "Inventory purchases",
            "Packaging",
            "Shipping & delivery",
            "Marketplace & channel fees",
        ),
        CategoryKind.EXPENSE: _COMMON_EXPENSES,
    },
    BusinessType.SERVICE: {
        CategoryKind.INCOME: (
            "Service revenue",
            "Retainers",
            "Reimbursed expenses",
            "Other income",
        ),
        CategoryKind.COST_OF_SALES: (
            "Contractors & freelancers",
            "Project materials",
            "Project travel",
        ),
        CategoryKind.EXPENSE: _COMMON_EXPENSES,
    },
}

# What each default category is to the calculation engine (by lower-case name).
DEFAULT_ROLES: dict[str, CategoryRole] = {
    "other income": CategoryRole.OTHER_INCOME,
    "packaging": CategoryRole.PACKAGING,
    "shipping & delivery": CategoryRole.SHIPPING,
    "marketplace & channel fees": CategoryRole.PAYMENT_FEE,
    "rent": CategoryRole.RENT,
    "salaries & wages": CategoryRole.SALARIES,
    "marketing & advertising": CategoryRole.MARKETING,
    "utilities": CategoryRole.UTILITIES,
    "bank & payment fees": CategoryRole.PAYMENT_FEE,
    "other expenses": CategoryRole.UNCATEGORISED,
    "refunds given": CategoryRole.REFUND,
    "discounts given": CategoryRole.DISCOUNT,
    "interest": CategoryRole.INTEREST,
    "income tax": CategoryRole.INCOME_TAX,
    "tax payments (gst/vat)": CategoryRole.TAX_PAYMENT,
    "loan repayments": CategoryRole.LOAN_REPAYMENT,
    "equipment purchases": CategoryRole.EQUIPMENT,
    "owner drawings": CategoryRole.OWNER_DRAWINGS,
    "depreciation": CategoryRole.DEPRECIATION,
}

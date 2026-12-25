"""Imports every ORM model so `Base.metadata` is complete (used by Alembic).

Add each new module's models here.
"""

from app.infrastructure.database.base import Base
from app.modules.activity.models import ActivityDay, LoginEvent
from app.modules.alerts.models import Alert, AlertFeedback, AlertRule, AlertRun
from app.modules.allocation.models import CostAllocation
from app.modules.assistant.models import AiFeedback, AiInsight, UsageRecord
from app.modules.audit.models import AuditEvent
from app.modules.billing.models import (
    ComplimentaryAccess,
    Coupon,
    Invoice,
    PaymentMethod,
    PaymentProvider,
    PlanFeature,
    SubscriptionItem,
    WebhookEvent,
)
from app.modules.businesses.models import Business, BusinessProfile, TaxRate
from app.modules.catalog.models import (
    Client,
    Product,
    ProductCostComponent,
    Project,
    SalesChannel,
    Service,
)
from app.modules.categories.models import Category
from app.modules.imports.models import ImportBatch, ImportRow, MappingTemplate
from app.modules.metrics.models import BalanceCheck
from app.modules.orders.models import SalesOrder, SalesOrderLine
from app.modules.platform.models import (
    AccountStatusChange,
    AdminAction,
    Payment,
    Plan,
    PlatformSetting,
    Subscription,
    SubscriptionEvent,
    SupportSession,
)
from app.modules.privacy.models import DeletionRequest
from app.modules.quick_entry.models import QuickEntryLog
from app.modules.scenarios.models import Budget, Scenario
from app.modules.security.models import (
    ApiActivity,
    FeatureFlag,
    FeatureOverride,
    SecurityAlert,
    SecurityEvent,
)
from app.modules.support.models import CustomerNote, Ticket, TicketMessage
from app.modules.transactions.models import Attachment, RecurringTemplate, Transaction
from app.modules.users.models import User

__all__ = [
    "AccountStatusChange",
    "ActivityDay",
    "AdminAction",
    "AiFeedback",
    "AiInsight",
    "Alert",
    "AlertFeedback",
    "AlertRule",
    "AlertRun",
    "ApiActivity",
    "Attachment",
    "AuditEvent",
    "BalanceCheck",
    "Base",
    "Budget",
    "Business",
    "BusinessProfile",
    "Category",
    "Client",
    "ComplimentaryAccess",
    "CostAllocation",
    "Coupon",
    "CustomerNote",
    "DeletionRequest",
    "FeatureFlag",
    "FeatureOverride",
    "ImportBatch",
    "ImportRow",
    "Invoice",
    "LoginEvent",
    "MappingTemplate",
    "Payment",
    "PaymentMethod",
    "PaymentProvider",
    "Plan",
    "PlanFeature",
    "PlatformSetting",
    "Product",
    "ProductCostComponent",
    "Project",
    "QuickEntryLog",
    "RecurringTemplate",
    "SalesChannel",
    "SalesOrder",
    "SalesOrderLine",
    "Scenario",
    "SecurityAlert",
    "SecurityEvent",
    "Service",
    "Subscription",
    "SubscriptionEvent",
    "SubscriptionItem",
    "SupportSession",
    "TaxRate",
    "Ticket",
    "TicketMessage",
    "Transaction",
    "UsageRecord",
    "User",
    "WebhookEvent",
]

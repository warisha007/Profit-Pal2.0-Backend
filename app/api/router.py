from typing import Any

from fastapi import APIRouter

from app.modules.alerts.router import router as alerts_router
from app.modules.allocation.router import router as allocation_router
from app.modules.assistant.router import router as assistant_router
from app.modules.billing.admin_router import router as billing_admin_router
from app.modules.billing.router import router as billing_router
from app.modules.billing.router import webhook_router as billing_webhook_router
from app.modules.businesses.router import router as business_router
from app.modules.catalog.router import router as catalog_router
from app.modules.categories.router import router as categories_router
from app.modules.exports.router import router as exports_router
from app.modules.imports.router import router as imports_router
from app.modules.metrics.router import router as metrics_router
from app.modules.orders.router import router as orders_router
from app.modules.platform.router import public_router as platform_public_router
from app.modules.platform.router import router as platform_router
from app.modules.privacy.router import router as privacy_router
from app.modules.quick_entry.router import router as quick_entry_router
from app.modules.reference.router import router as reference_router
from app.modules.scenarios.router import router as scenarios_router
from app.modules.security.router import public_router as security_public_router
from app.modules.security.router import router as security_router
from app.modules.support.router import admin_router as support_admin_router
from app.modules.support.router import router as support_router
from app.modules.transactions.router import router as transactions_router
from app.modules.users.router import router as users_router
from app.shared.schemas import ErrorResponse

API_V1_PREFIX = "/api/v1"

_COMMON_ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ErrorResponse} for status in (401, 403, 409, 422, 500, 503)
}

api_router = APIRouter(prefix=API_V1_PREFIX, responses=_COMMON_ERRORS)
api_router.include_router(users_router)
api_router.include_router(reference_router)
api_router.include_router(business_router)
api_router.include_router(categories_router)
api_router.include_router(catalog_router)
api_router.include_router(transactions_router)
api_router.include_router(quick_entry_router)
api_router.include_router(imports_router)
api_router.include_router(exports_router)
api_router.include_router(privacy_router)
api_router.include_router(metrics_router)
api_router.include_router(orders_router)
api_router.include_router(allocation_router)
api_router.include_router(alerts_router)
api_router.include_router(assistant_router)
api_router.include_router(scenarios_router)
api_router.include_router(platform_router)
api_router.include_router(platform_public_router)
api_router.include_router(support_router)
api_router.include_router(support_admin_router)
api_router.include_router(security_router)
api_router.include_router(security_public_router)
api_router.include_router(billing_router)
api_router.include_router(billing_webhook_router)
api_router.include_router(billing_admin_router)

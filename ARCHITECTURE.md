# Architecture

## Layers

| Layer | Location | Responsibility |
|---|---|---|
| API | `app/api/`, `app/modules/*/router.py`, `*/schemas.py` | HTTP routes, request/response schemas, dependencies, status codes. Routes stay thin. |
| Service | `app/modules/*/service.py` | Use cases and transaction boundaries (`commit()`), authorization-aware operations. |
| Domain | `app/modules/*/models.py` (+ future pure modules) | Entities, enums and invariants. Financial calculation rules will live in pure Python modules with no FastAPI dependency. |
| Infrastructure | `app/infrastructure/` | Database engine/sessions, token verification, future external services. |
| Core | `app/core/` | Settings, logging, exceptions, error handlers, middleware. |
| Shared | `app/shared/` | API schema conventions (camelCase, error envelope, pagination). |

Dependencies point inward: routers -> services -> models/infrastructure. Services raise
`AppError` subclasses (`app/core/exceptions.py`) and never build HTTP responses.

## Layout

```
app/
  main.py                       application factory + lifespan
  core/                         config, logging, exceptions, error_handlers, middleware, request_context
  api/                          router.py (/api/v1), dependencies.py (session, auth, roles, tenant)
  shared/schemas.py             ApiSchema, RequestSchema, ErrorResponse, Page
  infrastructure/
    database/                   base.py (metadata, mixins), session.py (engine, sessions), models.py (registry)
    authentication/             token_verifier.py (JWKS / JWT verification)
  modules/
    health/                     /health, /health/db
    users/                      accounts, just-in-time provisioning, /users/me
    businesses/                 tenant model + owner lookup (endpoints arrive with onboarding)
alembic/                        migrations
scripts/                        dev_auth (local tokens), set_super_admin
tests/  unit/ api/ integration/
```

A new feature is a new folder under `app/modules/` (`models.py`, `schemas.py`, `service.py`,
`router.py`), registered in `app/api/router.py` and `app/infrastructure/database/models.py`.

## Request lifecycle

1. **RequestContextMiddleware**: assigns the request ID (reuses a well-formed `X-Request-ID`),
   binds it to logs, adds security headers, logs one line per request (no query string).
2. **CORSMiddleware**: explicit origin allow-list.
3. **UnhandledErrorMiddleware**: turns unexpected exceptions into a generic 500 envelope (after
   logging), inside CORS so browsers still see the error.
4. **BodySizeLimitMiddleware**: rejects bodies over `MAX_REQUEST_BODY_BYTES` (413), with or
   without `Content-Length`.
5. **Router -> dependencies**: `get_db_session` opens a session. `get_verified_identity` checks
   the bearer token. `get_current_user` loads or provisions the account. `require_super_admin` /
   `get_current_business` narrow access.
6. **Service** performs the use case and commits.
7. **Error handlers** map `AppError`, validation errors and HTTP errors to
   `{"error": {"code", "message", "details", "requestId"}}`.
8. The session closes (rolled back if an exception escaped).

## Key decisions

| Decision | Reason |
|---|---|
| **Synchronous SQLAlchemy** with `def` routes (run in FastAPI's thread pool) | Simpler and less error-prone than async ORM usage. Throughput is ample for SME workloads. Revisit only with evidence. |
| **App factory** (`create_app(settings)`) plus lifespan-owned engine | No import-time side effects or global mutable state, and tests build isolated apps. |
| **Services commit explicitly** rather than committing in the dependency | A yield-dependency commit can run after the response is sent, so a failed commit could be reported as success. |
| **Supabase for identity and the database.** API verifies Supabase JWTs via JWKS and connects to Supabase PostgreSQL directly. | No password storage in ProfitPal, mature hosted flows for sign-up, reset and verification, and one provider to run. The frontend uses Supabase only for the session. All business data goes through our API, which does all authorization. Supabase's Data API is locked out of our tables (RLS with no policies). |
| **Just-in-time account provisioning** from the verified token | No forgeable "register" endpoint. Identity always comes from the token. |
| **One business per account**, tenant derived from the token | Matches the product (each user runs their own business). No client-supplied tenant IDs means no cross-tenant addressing. |
| **Pure ASGI middleware** (not `BaseHTTPMiddleware`) | Correct streaming and contextvar behaviour. |
| **uv-compiled, hashed lock files** | Reproducible, cross-platform installs (Windows dev, Linux on Render). |

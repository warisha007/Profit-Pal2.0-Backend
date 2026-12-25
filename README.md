# ProfitPal API

Backend for ProfitPal 2.0, a financial management SaaS for small and medium-sized businesses
(product-based and service-based).

**Stack:** Python 3.14 · FastAPI · Pydantic v2 · SQLAlchemy 2.0 · Alembic · psycopg 3 ·
PostgreSQL (Supabase) · Supabase Auth · deployed on Render.

## Status

Foundation only. Implemented: configuration, logging, error handling, middleware, database
layer, migrations, token verification, user accounts, the business (tenant) boundary, health
checks and the test suite. Financial modules are not implemented yet.

| Endpoint | Auth | Purpose |
|---|---|---|
| `GET /health` | none | Liveness (Render health check) |
| `GET /health/db` | none | Database round trip; `503` if unreachable |
| `GET /api/v1/users/me` | bearer | Current account (created on first sign-in) |

Interactive API docs: `http://localhost:8000/docs` (disabled in production by default).

## Quick start

```powershell
cd Profit-Pal2.0-Backend
py -3.14 -m venv .venv
.\.venv\Scripts\python -m pip install uv
.\.venv\Scripts\uv pip sync --require-hashes requirements-dev.txt
Copy-Item .env.example .env              # then fill in DATABASE_URL
.\.venv\Scripts\python -m scripts.dev_auth init
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\uvicorn app.main:create_app --factory --reload
```

Full instructions: [DEVELOPMENT.md](DEVELOPMENT.md).

## Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md): layers, modules, request lifecycle, decisions
- [SECURITY.md](SECURITY.md): authentication, authorization, tenant isolation, protections
- [DATABASE.md](DATABASE.md): schema, connections, migrations, money handling
- [DEVELOPMENT.md](DEVELOPMENT.md): setup, tests, quality checks, deployment

# Development

## Prerequisites

- **Python 3.14** (matches Render's runtime, pinned in `.python-version` and `render.yaml`).
  Windows: `py install 3.14`.
- **PostgreSQL 17** locally. Without admin rights or Docker, use the portable build:
  1. Download the EDB "binaries" zip for 17.x and extract it, e.g. to `%USERPROFILE%\pgsql-dist`.
  2. Initialise the cluster:
     `initdb -D %USERPROFILE%\pgdata\profitpal17 -U postgres -W -A scram-sha-256 -E UTF8`
  3. Start it:
     `pg_ctl -D %USERPROFILE%\pgdata\profitpal17 -l %USERPROFILE%\pgdata\pg.log -o "-c listen_addresses=localhost" start`
  4. Create a login role (e.g. `profitpal`) and the databases `profitpal_dev` and
     `profitpal_test`, owned by that role.

## Setup

```powershell
cd Profit-Pal2.0-Backend
py -3.14 -m venv .venv
.\.venv\Scripts\python -m pip install uv
.\.venv\Scripts\uv pip sync --require-hashes requirements-dev.txt
Copy-Item .env.example .env
```

Edit `.env`: set `DATABASE_URL` (local: `postgresql://profitpal:...@localhost:5432/profitpal_dev`,
or the Supabase Session pooler string) and the Supabase Auth values (`AUTH_ISSUER`,
`AUTH_AUDIENCE`, `AUTH_JWKS_URL`). For offline testing without Supabase, use the `dev_auth`
values shown in `.env.example` instead. Then:

```powershell
.\.venv\Scripts\python -m scripts.dev_auth init      # local signing key -> .dev-auth/
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\uvicorn app.main:create_app --factory --reload
```

Try it:

```powershell
$token = .\.venv\Scripts\python -m scripts.dev_auth token --sub dev-1 --email you@example.com
Invoke-RestMethod http://localhost:8000/api/v1/users/me -Headers @{Authorization = "Bearer $token"}
```

Make yourself the (single) super admin: `.\.venv\Scripts\python -m scripts.set_super_admin --email you@example.com`

## Tests

```powershell
.\.venv\Scripts\python -m pytest                  # everything
.\.venv\Scripts\python -m pytest tests/unit tests/api   # no database needed
.\.venv\Scripts\python -m pytest --cov=app --cov-report=term-missing:skip-covered   # with coverage
```

- **Unit** (`tests/unit`): config, token verification, logging/redaction, schemas.
- **API** (`tests/api`): full middleware/error stack, CORS, auth failures. No database.
- **Integration** (`tests/integration`): real PostgreSQL. Needs `TEST_DATABASE_URL`, either in the
  environment or in `.env.test`, e.g.
  `TEST_DATABASE_URL=postgresql://profitpal:...@localhost:5432/profitpal_test`.
  The database name **must end in `_test`**: the suite migrates it and truncates tables after
  each test. Without the variable these tests are skipped.
- Warnings are errors (`filterwarnings = error`), so deprecations surface immediately.

## Quality checks

```powershell
.\.venv\Scripts\ruff format .
.\.venv\Scripts\ruff check .
.\.venv\Scripts\mypy
```

## Dependencies

Direct dependencies and ranges: `pyproject.toml`. Exact versions with hashes: `requirements.txt`
(runtime, used by Render) and `requirements-dev.txt`. After changing `pyproject.toml`:

```powershell
.\.venv\Scripts\uv pip compile pyproject.toml --universal --python-version 3.14 --generate-hashes -o requirements.txt
.\.venv\Scripts\uv pip compile pyproject.toml --extra dev --universal --python-version 3.14 --generate-hashes -o requirements-dev.txt
.\.venv\Scripts\uv pip sync --require-hashes requirements-dev.txt
```

`--universal` resolves for every platform, so Linux-only packages (e.g. `uvloop`) are locked
even when compiling on Windows.

## Deployment (Render)

`render.yaml` (repository root) defines the web service:

- **Build:** `pip install --require-hashes -r requirements.txt`
- **Pre-deploy:** `alembic upgrade head` (paid instances. On the free plan run it manually from
  your machine with `DATABASE_URL` in `.env` set to the Supabase Session pooler string).
- **Start:** `uvicorn app.main:create_app --factory --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*" --no-access-log`
- **Health check:** `/health`

Environment variables to set in Render:

| Variable | Value |
|---|---|
| `PYTHON_VERSION` | `3.14.10` (in render.yaml) |
| `ENVIRONMENT` | `production` (in render.yaml) |
| `DATABASE_URL` | Supabase **Session pooler** string, with `?sslmode=require` |
| `CORS_ALLOWED_ORIGINS` | Vercel URL(s), https, comma-separated |
| `AUTH_ISSUER` | `https://fpqtjyumcgqgzdzocozm.supabase.co/auth/v1` (in render.yaml) |
| `AUTH_AUDIENCE` | `authenticated` (in render.yaml) |
| `AUTH_JWKS_URL` | `https://fpqtjyumcgqgzdzocozm.supabase.co/auth/v1/.well-known/jwks.json` (in render.yaml) |

Use the Session pooler, not the "Direct connection" string: Supabase's direct host is IPv6-only
and Render cannot reach it.

Optional: `LOG_LEVEL`, `DOCS_ENABLED`, `MAX_REQUEST_BODY_BYTES`, `DATABASE_POOL_SIZE`,
`DATABASE_STATEMENT_TIMEOUT_MS`. Production configuration is validated at startup: the service
refuses to boot with insecure settings.

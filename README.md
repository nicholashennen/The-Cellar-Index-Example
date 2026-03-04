# The Cellar Index

An AI-powered dashboard for analysing and visualising wine and whiskey investment portfolios.

Users upload a CSV of their holdings. The app fuzzy-matches each asset to a canonical **LWIN** (Liv-ex Wine Identifier), calculates portfolio metrics (total value, unrealised gain/loss, regional allocation, maturation timeline), and optionally generates a detailed AI deep-dive analysis via Google Gemini.

---

## Architecture

The application runs as **two separate processes** that communicate over HTTP. They do not share a database.

| Service | Stack | Default Port | Role |
|---|---|---|---|
| **Django** | Django 6.x, Python | 8000 | Web UI, user auth, session storage, CSV parsing, LWIN matching |
| **FastAPI sidecar** | FastAPI, Uvicorn | 8001 | Stateless AI service — receives asset JSON from Django, calls Gemini, returns structured analysis |

**Portfolio state** lives entirely in Django sessions (stored in `db.sqlite3`). The FastAPI sidecar is stateless and holds no data between requests.

```
Browser ──► Django :8000 ──► FastAPI sidecar :8001 ──► Google Gemini API
                │
                └──► db.sqlite3  (auth_user, django_session only)
```

---

## Starting and Stopping the Servers

Both servers must be running simultaneously for full functionality. The app degrades gracefully without FastAPI — CSV uploads still parse but AI header mapping and the Deep Dive Analysis are unavailable.

### Django

```bash
# Start
python manage.py runserver

# Stop
Ctrl+C
```

Django is available at `http://127.0.0.1:8000`.

### FastAPI Sidecar

```bash
# Start
uvicorn fastapi_app.main:app --host 0.0.0.0 --port 8001 --reload

# Stop
Ctrl+C
```

The sidecar is available at `http://127.0.0.1:8001`. The `/` endpoint returns a health-check JSON response.

> `manage.py` calls `load_dotenv()` on startup, so a `.env` file at the project root is automatically loaded for **both** the Django process and any environment variables read there.

---

## Environment Setup

Create a `.env` file in the project root:

```dotenv
GEMINI_API_KEY=your_google_gemini_api_key_here
AI_SIDECAR_URL=http://127.0.0.1:8001   # optional — this is the default
```

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `GEMINI_API_KEY` | For AI features | — | Authenticates requests to the Google Gemini API (used by the FastAPI sidecar) |
| `AI_SIDECAR_URL` | No | `http://127.0.0.1:8001` | Where Django sends AI requests |

> **Production note:** `SECRET_KEY` in `cellar_index/settings.py` is currently a hard-coded development key. Replace it with a secure random value and set `DEBUG = False` and `ALLOWED_HOSTS` before any public deployment.

---

## Installation

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Apply database migrations

```bash
python manage.py migrate
```

This creates the SQLite database (`db.sqlite3`) with Django's built-in tables (users, sessions, admin log). There are no custom app migrations.

### 3. Create an admin superuser (optional)

```bash
python manage.py createsuperuser
```

### 4. Place the LWIN database file

Copy `LWINdatabase.xlsx` into the `core/` directory:

```
core/LWINdatabase.xlsx
```

See [Required Data File](#required-data-file) for details.

---

## Required Data File

`core/LWINdatabase.xlsx` is the Liv-ex LWIN reference database used for asset matching. It is **not** included in this repository and must be obtained separately.

- **Without it:** every uploaded asset receives `lwin = 'N/A'` and LWIN-derived regional enrichment (country, sub-region) is unavailable. CSV uploads still work — matching simply falls back to the raw CSV values.
- **Updating it:** replace the file on disk and restart Django. The file is loaded lazily on first request and then cached in-process memory for the lifetime of the server process.

---

## How It Works

### CSV Upload Flow

1. User selects a CSV file and submits the upload form (`POST /upload-csv/`).
2. Django reads the column headers and sends them to the FastAPI sidecar (`POST /map-headers`). Gemini maps arbitrary header names to the internal schema fields (`name`, `vintage`, `region`, `unitPrice`, `marketValue`, `quantityOwned`, etc.).
3. Django iterates every row in the CSV:
   - Normalises and type-casts each field using the mapping.
   - Calls `find_lwin_match()` in `core/views.py` — a `rapidfuzz` fuzzy search against the in-memory LWIN dictionary built from the Excel file.
   - Enriches the asset with LWIN-derived `lwinCountry`, `lwinRegion`, and `lwinSubRegion`.
4. Processed assets are stashed in the `UPLOAD_STASH` in-process dictionary under a UUID key.
5. The browser is served a streaming progress page (using `StreamingHttpResponse`) with live `<script>updateProgress(…)</script>` chunks driving a frontend progress bar.
6. On completion the browser is redirected to `GET /finalize-upload/?id=<uuid>`, which moves the stash entry into the Django session and redirects to the dashboard.

> **Important:** `UPLOAD_STASH` is an in-process Python dict. It will not survive a Django server restart and does not work across multiple worker processes.

### Dashboard

The `dashboard` view (`GET /dashboard/`) reads `portfolio_assets` from the session and computes:

- **Summary metrics:** total market value, total cost basis, realised and unrealised gain/loss.
- **Regional breakdown:** assets grouped by normalised region, with value, percentage allocation, and hardcoded yield/volatility heuristics.
- **Maturation projections:** asset-level drink/sell windows derived from vintage year.
- **Executive summary + next steps:** brief text generated from the computed metrics.

The rendered page includes:

- A **Leaflet.js map** plotting asset holdings by global region.
- A **regional analysis sidebar** with allocation percentages.
- A **projection chart** showing portfolio value over time.
- A **full asset table** with LWIN codes, maturation stage, and trade info.
- A **Deep Dive Analysis section** loaded asynchronously (see below).

### Deep Dive Analysis

Triggered by a button on the dashboard, which fires `POST /api/generate-deep-dive/`.

1. The Django view retrieves `portfolio_assets` from the session and calls `generate_deep_dive_analysis()` in `core/gemini.py`.
2. `gemini.py` enriches assets with LWIN data and sends them as JSON to the FastAPI sidecar (`POST /analyze`).
3. The FastAPI sidecar pre-calculates deterministic metrics client-side to anchor the AI response (totals, category split, regional allocation, top performers by RoI, average age of holdings).
4. A structured prompt is sent to **`gemini-2.5-flash-lite`** (falls back to `gemini-2.5-flash` on API error) with a strict `response_schema` enforcing the full JSON output shape.
5. The sidecar post-processes the response, fills in any missing defaults, and returns the enriched JSON.
6. Django returns this JSON to the browser, where the dashboard JS renders the sections.

**Response sections:**

| Section | Contents |
|---|---|
| `deepDiveSections` | 4 narrative paragraphs: Executive Summary, Asset Allocation, Performance & Risk, Future Outlook |
| `assetAllocation` | Category split (Wine / Whiskey), regional weighting, producer concentration |
| `performanceMetrics` | Cost basis, current FMV, total growth %, top and bottom performers |
| `maturationAnalysis` | Drink/sell windows, vintage distribution, per-asset maturation stage, cellar maturity rating |
| `marketLiquidity` | Exit strategy rating, volatility index, liquidity summary |
| `provenanceInsights` | Per-producer credit rating and historical significance |
| `storageRisk` | Estimated angels' share, insurance recommendation |

The deep dive request has a 120-second timeout. HTTP calls use a persistent `requests.Session` with exponential backoff (3 attempts, 0.8 s base jitter).

### LWIN Matching

`find_lwin_match()` in `core/views.py`:

1. On first call, `get_lwin_df()` loads `core/LWINdatabase.xlsx` into a Pandas DataFrame and builds in-memory dicts for O(1) lookups.
2. The asset name string is fuzzy-matched against all LWIN display names using `rapidfuzz.process.extractOne()` with a score cutoff.
3. If a match is found, the LWIN code and related geographic metadata are returned.
4. The function also supports **reverse lookup**: given an LWIN code, it returns country / region / sub-region (used when the CSV already contains an LWIN value).

### User Authentication

- Standard Django `auth` framework.
- Registration at `/register/` uses `CustomUserCreationForm` (defined in `core/forms.py`), which extends Django's built-in form with a required, unique-validated email field.
- On successful registration the user is automatically logged in and redirected to the dashboard.
- **Guests** (unauthenticated users) can click "Load Sample Data" to view the dashboard with 5 hardcoded sample assets. The `is_guest_sample` session flag gates this access path. Guests cannot use the upload or clear-dashboard endpoints.

---

## URL Reference

| URL | View | Auth Required | Description |
|---|---|---|---|
| `/` | `index` | No | Landing page; redirects to dashboard if session has data |
| `/register/` | `register` | No | User registration |
| `/dashboard/` | `dashboard` | Guest session or login | Main portfolio dashboard |
| `/load-sample/` | `load_sample` | No | Loads 5 sample assets into session |
| `/upload-csv/` | `upload_csv` | No (but stash is per-process) | Streaming CSV upload and processing |
| `/finalize-upload/` | `finalize_upload` | Yes | Moves stash → session; redirects to index |
| `/clear-dashboard/` | `clear_dashboard` | Yes | Removes portfolio data from session |
| `/legal/` | `legal` | No | Legal disclaimer page |
| `/api/generate-deep-dive/` | `generate_deep_dive` | Session required | Triggers and returns the Gemini deep-dive JSON |
| `/admin/` | Django admin | Superuser | Manage users, groups, sessions |
| `/accounts/…` | Django auth views | Varies | Login, logout, password reset |

---

## Maintenance

### Django Admin

Available at `/admin/`. No custom models are registered — you can manage `User` and `Group` records only. To access it you need a superuser account (`python manage.py createsuperuser`).

### Database

- **Engine:** SQLite (`db.sqlite3` at project root).
- **Custom tables:** none. The app has no custom Django models — all portfolio data lives in sessions.
- **Migrations:** because there are no custom models, no custom migrations have been generated. Running `python manage.py migrate` on a fresh checkout is sufficient.

  If you add a model to `core/models.py` in future:

  ```bash
  python manage.py makemigrations core
  python manage.py migrate
  ```

### Sessions

- Sessions are stored in the `django_session` database table and survive server restarts.
- Portfolio data (`portfolio_assets`) is stored as plain JSON in the session — be mindful of this when handling sensitive client data.
- `UPLOAD_STASH` (the in-process upload buffer) is **not** persisted. Any in-flight upload will fail if Django restarts mid-request.
- Multi-worker deployments (e.g. Gunicorn with multiple workers) require a shared session/cache backend (Redis, Memcache) for `UPLOAD_STASH` to function correctly.

### LWIN Database File

- Path: `core/LWINdatabase.xlsx`
- The file is loaded once per process lifetime (lazy on first upload request).
- To update: replace the file on disk and restart Django.

### Adding or Updating Dependencies

```bash
pip install <package>
pip freeze > requirements.txt
```

Commit the updated `requirements.txt`.

### Production Checklist

Before deploying to a publicly accessible server:

- [ ] Replace `SECRET_KEY` in `cellar_index/settings.py` with a secure random value (use `django-admin generate-secret-key` or `secrets.token_hex(50)`).
- [ ] Set `DEBUG = False`.
- [ ] Set `ALLOWED_HOSTS` to your domain(s).
- [ ] Serve static files via a web server (Nginx, WhiteNoise) rather than Django's dev server.
- [ ] Replace the SQLite session backend with a proper cache backend (Redis) if running multiple workers.
- [ ] Set `GEMINI_API_KEY` securely (environment variable or secrets manager — not in `.env` committed to version control).

---

## Key Files Reference

| File | Purpose |
|---|---|
| `cellar_index/settings.py` | Django configuration — database, installed apps, auth redirects, static files |
| `cellar_index/urls.py` | Root URL routing — wires `core.urls`, `admin/`, and `accounts/` |
| `core/views.py` | All business logic: LWIN matching, CSV processing, metric computation, dashboard rendering |
| `core/forms.py` | `CustomUserCreationForm` — registration form with email uniqueness validation |
| `core/gemini.py` | HTTP client bridge from Django to the FastAPI sidecar (connection pooling, retry logic) |
| `fastapi_app/main.py` | FastAPI sidecar — `/map-headers` and `/analyze` endpoints, Gemini SDK calls |
| `core/templates/core/dashboard.html` | Full dashboard UI — Leaflet map, charts, asset table, Deep Dive section |
| `core/LWINdatabase.xlsx` | *(not in repo)* Liv-ex LWIN reference database used for fuzzy asset matching |
| `db.sqlite3` | SQLite database — Django auth tables and session store |
| `requirements.txt` | Python dependency list |


# Biblion

The curriculum-based online library. An institution's prospectus defines every department, programme and module; lecturers publish resources against those modules; students study them with Biblion AI. Dar es Salaam Institute of Technology (DIT) is the bundled sample institution.

Live: <https://curriculum-based-online-library.onrender.com>

## Roles

| Role | Does |
| --- | --- |
| Curriculum Administrator (`/admin`) | Uploads, publishes and undoes the prospectus. Places any student. Reads the audit log. |
| Head of Department (`/department`) | Adds, edits and archives modules and academic years in their department. Approves lecturers and module claims. Places students. |
| Lecturer (`/lecturer`) | Claims modules, publishes topics and resources, posts announcements, answers anonymous questions. |
| Student (`/student`) | Browses their modules, studies and downloads resources, asks lecturers, uses Biblion AI. |

How the prospectus is read, checked, published and undone: [docs/CURRICULUM_ARCHITECTURE.md](docs/CURRICULUM_ARCHITECTURE.md).

## Run locally

Python 3.13 (`.python-version`).

```sh
pip install -r requirements.txt
python app.py            # http://127.0.0.1:5080
```

On Windows, double-click `START_HERE.bat`: **1** creates and opens `.env`, **2** runs the tests, **3** starts the site, **4** opens the deploy guide.

No configuration is needed locally: the database is a SQLite file in `data/`, and the first start publishes the bundled DIT prospectus (about a minute) and creates demo accounts:

| Role | Email | Password |
| --- | --- | --- |
| Student | `student@dit.ac.tz` | `Student@123` |
| Lecturer | `lecturer@dit.ac.tz` | `Lecturer@123` |

- **Head of Department:** *Create account* with a `5000…` staff number and `HOD_ACTIVATION_CODE`.
- **Curriculum Administrator:** *Create account* with a `9000…` staff number and `ADMIN_ACTIVATION_CODE`, or `flask create-curriculum-admin --email … --name …`.

Tests: `pip install -r requirements-dev.txt`, then `python -m pytest` (disposable database, no network).

## Configuration

Environment variables or a `.env` file; `.env.example` documents each one. Never commit secrets.

| Variable | Purpose |
| --- | --- |
| `INSTITUTION_NAME`, `INSTITUTION_SHORT_NAME`, `INSTITUTION_COUNTRY`, `INSTITUTION_REGULATOR`, `INSTITUTION_LEVEL_NAME` | The institution served. Empty keeps the DIT sample. |
| `APP_ENV` | `production` enforces the required secrets below |
| `SECRET_KEY`, `DATABASE_URL` | Required in production. `DATABASE_URL` is a Postgres URL (Supabase Session pooler); empty uses SQLite |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_STORAGE_BUCKET` | Private file storage; required in production |
| `INITIAL_STUDENT_PASSWORD`, `INITIAL_LECTURER_PASSWORD` | Demo account passwords; 12+ characters in production |
| `HOD_ACTIVATION_CODE`, `ADMIN_ACTIVATION_CODE` | Codes for registering an HOD or a Curriculum Administrator (16+ characters). The admin code falls back to the HOD code |
| `LOAD_BUNDLED_PROSPECTUS` | `1` (default) publishes the bundled prospectus on first start |
| `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_ENABLE_WEB_GROUNDING` | Biblion AI. Without a key the rest of the site works |
| `SMTP_*`, `MAIL_FROM`, `PUBLIC_BASE_URL` | Optional email notifications |
| `SOMA_*` | Read-only student-records adapter; reports "not configured" until the institution supplies an API |

Schedule `flask --app app send-study-reminders` daily: it tells students about new lecturer files in their modules, and sends nothing when there are none.

## Deploy and uptime

Render (free web service) + Supabase (free Postgres and storage), defined in `render.yaml`. Steps, the keep-alive job and its limits: [DEPLOY_RENDER.md](DEPLOY_RENDER.md).

The site keeps running when the database is unreachable: pages show a "Back in a moment" screen, API calls get `503` JSON, and it reconnects by itself. `GET /health` is liveness (always `200`); `GET /health/db` is `200` only when the database answers.

## Connecting other systems

- **REST API** under `/api/v1` (session sign-in, role-scoped JSON): curriculum, programmes, modules, resources, the student's academic context and recommendations, prospectus versions. See section 6 of the architecture doc.
- **Student records (SOMA):** `biblion/integrations/soma.py` is the read-only adapter boundary.
- **Monitoring:** `/health` and `/health/db` for uptime checkers.

## Code map

| Path | Contents |
| --- | --- |
| `app.py`, `wsgi.py` | Entry points (`python app.py`; Gunicorn imports `wsgi:app`) |
| `biblion/factory.py` | `create_app` |
| `biblion/config.py` | Settings from the environment, institution |
| `biblion/database.py` | Start-up, idempotent schema migrations, database outage handling |
| `biblion/web.py` | Error pages, maintenance gate, security headers, health checks, template globals |
| `biblion/models.py` | Data model |
| `biblion/routes/` | Blueprints: `main`, `auth`, `student`, `lecturer`, `department` (HOD), `admin`, `ai`, `api`, `profile`, `notifications` |
| `biblion/curriculum/` | Prospectus reading and publishing, hierarchy, student placement, duplicate merge |
| `biblion/ai/` | Biblion AI: retrieval, prompts, answer rendering |
| `biblion/learning/` | Insights, recommendations, activity tracking |
| `biblion/messaging/` | Announcements, notifications, email |
| `biblion/files/` | Text extraction, file storage (local or Supabase) |
| `biblion/integrations/soma.py` | Student-records adapter |
| `biblion/navigation.py`, `biblion/permissions.py`, `biblion/audit.py`, `biblion/cli.py` | Role menus, access rules, audit log, `flask` commands |
| `biblion/templates/`, `biblion/static/` | Pages, CSS, JS, icons |
| `tests/` | pytest suite |
| `.github/workflows/` | Tests on every push; keep-alive ping every 10 minutes |

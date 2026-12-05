# Biblion API

Read access to the published curriculum, resource metadata and user directory for other systems, plus signed webhooks when the curriculum changes.

- Base URL: `https://<your-host>/api/v1`
- Machine-readable spec (OpenAPI 3.1): `GET /api/v1/openapi.json`
- Code: `biblion/routes/api.py`, `biblion/integrations/{api_keys,webhooks,openapi}.py`, admin UI `biblion/routes/integrations.py`

## Authentication

The Curriculum Administrator creates keys at **Admin → Integrations** (`/admin/integrations`): a name, scopes and an expiry (30, 90, 365 days or never). The key (`bib_…`) is shown once. Biblion stores only its SHA-256 hash and the first 12 characters, so a lost key cannot be recovered: revoke it and create a new one. Creating and revoking keys is recorded in the audit log; the list shows when each key was last used.

```
curl -H "Authorization: Bearer bib_xxxxxxxx" https://<host>/api/v1/modules
```

Key requests are stateless (no cookie is read or set) and need no CSRF token. A signed-in browser session also works on the same endpoints and keeps the user's normal role scoping; session `POST`s need the `X-CSRFToken` header.

| Scope | Gives |
|---|---|
| `curriculum:read` | departments, programmes, levels, modules, curriculum versions, curriculum tree |
| `resources:read` | metadata of verified resources in published modules |
| `users:read` | active users: id, role, name, department, student placement (programme, NTA level, semester, academic year) |
| `users:identity` | adds email and registration number to the user directory (implies `users:read`) |

Every valid key can read `/institution`. Passwords, password hashes, profile photos, activity and AI history are never exposed. `/me/*` and `/ai/ask` are for signed-in users only; keys get `403 session_required`.

What keys see: published, active modules only (`include_archived=1` adds archived ones; drafts never), verified resources in published modules, and curriculum versions that are live or replaced. Resource file downloads are not served over the API: the metadata has `has_file`, `mime_type`, `file_size_bytes`, any public `external_url`, and `view_url` (the Biblion page, which needs a signed-in user).

## Endpoints

| Method | Path | Scope | Notes |
|---|---|---|---|
| GET | `/health` | none | 200 when the database answers, else 503 |
| GET | `/openapi.json` | none | this API's OpenAPI 3.1 document |
| GET | `/institution` | any key | institution from `INSTITUTION_*` settings, live curriculum version |
| GET | `/departments` | curriculum:read | |
| GET | `/programmes` | curriculum:read | `department_id` |
| GET | `/levels` | curriculum:read | NTA levels with semesters; `programme_id` |
| GET | `/curriculum` | curriculum:read | nested tree department → programme → level → semester → module |
| GET | `/modules` | curriculum:read | `department_id`, `programme_id`, `level`, `semester`, `semester_id`, `code`, `include_archived`, `updated_since`, paginated |
| GET | `/modules/{id}` | curriculum:read | with `prerequisites` and `required_by` |
| GET | `/curriculum/versions` | curriculum:read | |
| GET | `/curriculum/versions/{id}` | curriculum:read | staged entries only for administrators and HODs (session) |
| GET | `/resources` | resources:read | `module_id`, `resource_type`, `updated_since`, paginated |
| GET | `/resources/{id}` | resources:read | |
| GET | `/users` | users:read | `role`, `department_id`, `programme_id`, paginated; session: administrator only |
| GET | `/users/{id}` | users:read | |
| POST | `/ai/ask` | session (student) | |
| GET | `/me/academic-context`, `/me/recommendations` | session (student) | |

There are no write endpoints for keys. Official student records stay in SOMA (see below).

## Pagination and sync

List endpoints marked *paginated* take `page` (from 1) and `per_page` (1–500, default 100) and return:

```json
{"modules": [...], "pagination": {"page": 1, "per_page": 100, "total": 412, "pages": 5, "next_page": 2}}
```

Keep fetching while `next_page` is not null. To sync incrementally, store the time you started and pass it next run as `updated_since` (ISO 8601, e.g. `2026-01-31T00:00:00Z`, compared in UTC). Archived modules change `updated_at`, so request them with `include_archived=1` to see removals.

## Errors and limits

Every error is JSON with a stable `code`:

```json
{"ok": false, "error": "This API key needs the 'resources:read' scope.", "code": "insufficient_scope"}
```

| Status | `code` |
|---|---|
| 400 | `invalid_parameter`, `bad_request` |
| 401 | `invalid_api_key` (unknown, revoked or expired), `unauthorized` (no credentials) |
| 403 | `insufficient_scope`, `session_required`, `forbidden` |
| 404 | `not_found` |
| 429 | `rate_limited` (see `Retry-After`) |
| 503 | database reconnecting; retry shortly |

Rate limit: 120 requests a minute per key (`API_RATE_LIMIT_PER_MINUTE`). Responses carry `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset`. The counter is kept in each server process's memory, so with several worker processes the effective limit is that many times higher, and it resets on restart.

## Webhooks

Add a URL and pick events at **Admin → Integrations**. The signing secret (`whsec_…`) is shown once; Biblion keeps it to sign deliveries. URLs must be `https` (`http://localhost` is allowed outside production). In production, hosts that resolve to private or loopback addresses are refused and redirects are not followed.

| Event | When |
|---|---|
| `curriculum.published` | a prospectus went live |
| `curriculum.undone` | the live prospectus was undone |
| `resource.published` | a resource became visible to students |
| `module.archived` | a Head of Department archived a module |

Each delivery is a `POST` with a JSON body:

```json
{"id": "6f1c…", "event": "module.archived", "created_at": "2026-12-05T10:00:00+00:00",
 "institution": "DIT", "data": {"module": {"id": 42, "code": "…", "name": "…"}}}
```

and headers `X-Biblion-Event`, `X-Biblion-Delivery` (same as `id`), `X-Biblion-Timestamp` (Unix seconds) and `X-Biblion-Signature: sha256=<hex>`, the HMAC-SHA256 of `"<timestamp>.<raw body>"` with your secret. Verify before trusting it:

```python
import hashlib, hmac, time

def verify(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    if abs(time.time() - int(timestamp)) > 300:      # reject replays older than 5 minutes
        return False
    expected = "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body,
                                    hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)

# Flask receiver
# ok = verify(SECRET, request.headers["X-Biblion-Timestamp"], request.get_data(),
#             request.headers["X-Biblion-Signature"])
```

Reply with any 2xx within 5 seconds. Delivery is best-effort: it happens after Biblion's change is committed, in a background thread, with no retries, and a failure never affects the user who made the change. The admin page shows each endpoint's last status and error, and **Send test** posts a `ping` event. If you miss events, reconcile with `updated_since`.

## SOMA

SOMA remains the authoritative system for official student records; Biblion never writes to it. The read-only adapter boundary is `biblion/integrations/soma.py` (`SOMA_ADAPTER=none|http|mock`); no official SOMA API contract has been supplied, so the HTTP adapter refuses to run until its endpoint and field mapping are configured from DIT's documentation. See `docs/CURRICULUM_ARCHITECTURE.md`.

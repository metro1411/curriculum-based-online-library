"""OpenAPI 3.1 description of /api/v1, served at /api/v1/openapi.json.

Keep this in step with biblion/routes/api.py: tests/test_api_keys.py fails
when a route is missing here or a path here has no route.
"""

from __future__ import annotations

from biblion.integrations.api_keys import SCOPES
from biblion.integrations.webhooks import EVENTS


def _ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def _query(name, description, schema_type="integer", **extra):
    return {"name": name, "in": "query", "required": False, "description": description,
            "schema": {"type": schema_type, **extra}}


def _path_id(name):
    return {"name": name, "in": "path", "required": True, "schema": {"type": "integer"}}


_PAGE = [
    _query("page", "Page number, from 1.", minimum=1, default=1),
    _query("per_page", "Items per page (1-500).", minimum=1, maximum=500, default=100),
]
_UPDATED_SINCE = _query("updated_since", "Only items changed at or after this ISO 8601 date-time (UTC).",
                        "string", format="date-time")

_ERRORS = {
    "400": {"$ref": "#/components/responses/BadRequest"},
    "401": {"$ref": "#/components/responses/Unauthorized"},
    "403": {"$ref": "#/components/responses/Forbidden"},
    "429": {"$ref": "#/components/responses/RateLimited"},
}


def _ok(description, properties, required=None):
    return {"200": {"description": description, "content": {"application/json": {"schema": {
        "type": "object", "properties": properties, "required": required or list(properties)}}}}}


def _get(summary, scope, responses, *, parameters=None, session="any user", not_found=False, tag="Curriculum"):
    security = [{"bearerAuth": []}, {"sessionCookie": []}] if session else [{"bearerAuth": []}]
    description = f"API key scope: `{scope}`." if scope else "Any valid API key."
    if session:
        description += f" Browser session: {session}."
    operation = {
        "summary": summary, "description": description, "tags": [tag],
        "security": security, "parameters": parameters or [],
        "responses": {**responses, **_ERRORS},
    }
    if not_found:
        operation["responses"]["404"] = {"$ref": "#/components/responses/NotFound"}
    return {"get": operation}


def _list(item, key):
    return {key: {"type": "array", "items": _ref(item)}, "pagination": _ref("Pagination")}


def _session(summary, method="get", body=None):
    operation = {
        "summary": summary, "tags": ["Signed-in user"], "security": [{"sessionCookie": []}],
        "description": "Browser session only; API keys get 403 `session_required`.",
        "responses": {"200": {"description": "OK", "content": {"application/json": {"schema": {"type": "object"}}}},
                      **_ERRORS},
    }
    if body:
        operation["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    return {method: operation}


def build_spec(server_url="/api/v1"):
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Biblion API",
            "version": "1.0.0",
            "description": "Read access to the published curriculum, resource metadata and user directory "
                           "for other systems. See docs/API.md.",
        },
        "servers": [{"url": server_url}],
        "tags": [{"name": n} for n in ("Service", "Curriculum", "Resources", "Users", "Signed-in user")],
        "paths": {
            "/health": {"get": {
                "summary": "Service and database health", "tags": ["Service"], "security": [],
                "responses": {
                    "200": {"description": "Healthy", "content": {"application/json": {"schema": _ref("Health")}}},
                    "503": {"description": "Database unreachable",
                            "content": {"application/json": {"schema": _ref("Health")}}},
                },
            }},
            "/openapi.json": {"get": {
                "summary": "This document", "tags": ["Service"], "security": [],
                "responses": {"200": {"description": "OpenAPI 3.1 document",
                                      "content": {"application/json": {"schema": {"type": "object"}}}}},
            }},
            "/institution": _get("Institution and live curriculum", None, _ok("Institution", {
                "institution": _ref("Institution"), "app_name": {"type": "string"},
                "api_version": {"type": "string"},
                "live_curriculum": {"oneOf": [_ref("CurriculumVersion"), {"type": "null"}]},
            }), tag="Service"),
            "/departments": _get("Departments", "curriculum:read", _ok("Departments", {
                "departments": {"type": "array", "items": _ref("Department")}})),
            "/curriculum": _get("Nested curriculum tree (keys: published modules only)", "curriculum:read",
                                _ok("Tree", {"departments": {"type": "array", "items": {"type": "object"}}})),
            "/programmes": _get("Programmes", "curriculum:read", _ok("Programmes", {
                "programmes": {"type": "array", "items": _ref("Programme")}}),
                parameters=[_query("department_id", "Filter by department.")]),
            "/levels": _get("NTA levels with their semesters", "curriculum:read", _ok("Levels", {
                "levels": {"type": "array", "items": _ref("Level")}}),
                parameters=[_query("programme_id", "Filter by programme.")]),
            "/modules": _get("Modules", "curriculum:read", _ok("Modules", _list("Module", "modules")), parameters=[
                _query("department_id", "Filter by department."),
                _query("programme_id", "Filter by programme."),
                _query("level", "Filter by NTA level number, e.g. 6."),
                _query("semester", "Filter by semester number within the level, e.g. 1."),
                _query("semester_id", "Filter by semester id."),
                _query("code", "Exact module code (case-insensitive).", "string"),
                _query("include_archived", "API keys: also return archived modules (1/true).", "boolean"),
                _UPDATED_SINCE, *_PAGE,
            ]),
            "/modules/{module_id}": _get("One module with prerequisites and dependants", "curriculum:read",
                                         _ok("Module", {"module": _ref("ModuleDetail")}),
                                         parameters=[_path_id("module_id")], not_found=True),
            "/curriculum/versions": _get("Curriculum (prospectus) versions", "curriculum:read", _ok("Versions", {
                "versions": {"type": "array", "items": _ref("CurriculumVersion")}})),
            "/curriculum/versions/{version_id}": _get(
                "One curriculum version (staged entries for administrators and HODs only)", "curriculum:read",
                _ok("Version", {"version": _ref("CurriculumVersion")}),
                parameters=[_path_id("version_id")], not_found=True),
            "/resources": _get("Resource metadata (keys: verified, in published modules)", "resources:read",
                               _ok("Resources", _list("Resource", "resources")), tag="Resources", parameters=[
                                   _query("module_id", "Filter by module."),
                                   _query("resource_type", "Filter by type, e.g. notes.", "string"),
                                   _UPDATED_SINCE, *_PAGE]),
            "/resources/{resource_id}": _get("One resource", "resources:read",
                                             _ok("Resource", {"resource": _ref("Resource")}), tag="Resources",
                                             parameters=[_path_id("resource_id")], not_found=True),
            "/users": _get("Active users (no email unless users:identity)", "users:read",
                           _ok("Users", _list("User", "users")), session="Curriculum Administrator only",
                           tag="Users", parameters=[
                               _query("role", "student, lecturer, department_head or admin.", "string",
                                      enum=["student", "lecturer", "department_head", "admin"]),
                               _query("department_id", "Filter by department."),
                               _query("programme_id", "Filter by programme."), *_PAGE]),
            "/users/{user_id}": _get("One active user", "users:read", _ok("User", {"user": _ref("User")}),
                                     session="Curriculum Administrator only", tag="Users",
                                     parameters=[_path_id("user_id")], not_found=True),
            "/ai/ask": _session("Ask Biblion AI (students)", "post", {
                "type": "object", "required": ["question"],
                "properties": {"question": {"type": "string", "maxLength": 4000}, "mode": {"type": "string"},
                               "module_id": {"type": "integer"}}}),
            "/me/academic-context": _session("The signed-in student's academic placement"),
            "/me/recommendations": _session("Curriculum-based recommendations for the signed-in student"),
        },
        "webhooks": {
            name: {"post": {
                "summary": summary,
                "description": "Signed with HMAC-SHA256: `X-Biblion-Signature: sha256=hex(hmac(secret, "
                               "timestamp + '.' + raw_body))`, timestamp in `X-Biblion-Timestamp`.",
                "parameters": [
                    {"name": "X-Biblion-Event", "in": "header", "required": True, "schema": {"type": "string"}},
                    {"name": "X-Biblion-Delivery", "in": "header", "required": True, "schema": {"type": "string"}},
                    {"name": "X-Biblion-Timestamp", "in": "header", "required": True, "schema": {"type": "string"}},
                    {"name": "X-Biblion-Signature", "in": "header", "required": True, "schema": {"type": "string"}},
                ],
                "requestBody": {"content": {"application/json": {"schema": _ref("WebhookEvent")}}},
                "responses": {"200": {"description": "Any 2xx marks the delivery as received."}},
            }} for name, summary in EVENTS.items()
        },
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer",
                               "description": "API key created at /admin/integrations. Scopes: " + "; ".join(
                                   f"`{k}` {v}" for k, v in SCOPES.items())},
                "sessionCookie": {"type": "apiKey", "in": "cookie", "name": "session",
                                  "description": "Signed-in browser session (CSRF token needed for POST)."},
            },
            "responses": {
                "BadRequest": _error_response("Invalid parameter"),
                "Unauthorized": _error_response("Missing, unknown, revoked or expired credentials"),
                "Forbidden": _error_response("Missing scope or role"),
                "NotFound": _error_response("Not found or not visible to the caller"),
                "RateLimited": _error_response("Too many requests; see Retry-After"),
            },
            "schemas": _SCHEMAS,
        },
    }


def _error_response(description):
    return {"description": description, "content": {"application/json": {"schema": _ref("Error")}}}


_STR = {"type": "string"}
_NSTR = {"type": ["string", "null"]}
_INT = {"type": "integer"}
_NINT = {"type": ["integer", "null"]}
_BOOL = {"type": "boolean"}
_REF_NAME = {"type": ["object", "null"], "properties": {"id": _INT, "name": _STR}}

_SCHEMAS = {
    "Error": {"type": "object", "required": ["ok", "error", "code"], "properties": {
        "ok": {"const": False}, "error": _STR,
        "code": {"type": "string", "description": "e.g. invalid_api_key, insufficient_scope, rate_limited, "
                                                  "session_required, invalid_parameter, not_found"}}},
    "Pagination": {"type": "object", "properties": {
        "page": _INT, "per_page": _INT, "total": _INT, "pages": _INT, "next_page": _NINT}},
    "Health": {"type": "object", "properties": {
        "ok": _BOOL, "status": _STR, "database": _STR, "api_version": _STR}},
    "Institution": {"type": "object", "properties": {
        "name": _STR, "short_name": _STR, "country": _STR, "regulator": _STR, "level_name": _STR}},
    "Department": {"type": "object", "properties": {
        "id": _INT, "name": _STR, "slug": _STR, "description": _NSTR, "is_active": _BOOL,
        "programme_count": _INT}},
    "Programme": {"type": "object", "properties": {
        "id": _INT, "name": _STR, "slug": _STR, "department_id": _INT, "department": _STR,
        "description": _NSTR, "is_active": _BOOL}},
    "Level": {"type": "object", "properties": {
        "id": _INT, "programme_id": _INT, "level_number": _INT, "label": _STR, "year_label": _NSTR,
        "is_active": _BOOL, "semesters": {"type": "array", "items": {"type": "object", "properties": {
            "id": _INT, "semester_number": _INT, "is_active": _BOOL}}}}},
    "ModuleRef": {"type": "object", "properties": {"id": _INT, "code": _NSTR, "name": _STR}},
    "Module": {"type": "object", "properties": {
        "id": _INT, "name": _STR, "code": _NSTR, "description": _NSTR, "module_type": _STR,
        "type_label": _STR, "credits": _NSTR, "department_id": _INT, "department": _STR,
        "programme_id": _INT, "programme": _STR, "nta_level": _INT, "year_label": _NSTR,
        "semester_id": _INT, "semester": _INT,
        "prerequisites": {"type": "array", "items": _ref("ModuleRef")},
        "curriculum_version": _NSTR, "provenance": _NSTR, "academic_year": _NSTR,
        "publication_status": _STR, "is_archived": _BOOL,
        "updated_at": {"type": ["string", "null"], "format": "date-time"}, "resource_count": _INT}},
    "ModuleDetail": {"allOf": [_ref("Module"), {"type": "object", "properties": {
        "required_by": {"type": "array", "items": _ref("ModuleRef")}}}]},
    "CurriculumVersion": {"type": "object", "properties": {
        "id": _INT, "label": _STR, "academic_year": _STR, "status": _STR, "is_demo": _BOOL,
        "published_at": {"type": ["string", "null"], "format": "date-time"},
        "updated_at": {"type": ["string", "null"], "format": "date-time"}, "modules": _INT,
        "entries": {"type": "array", "items": {"type": "object"}}}},
    "Resource": {"type": "object", "properties": {
        "id": _INT, "title": _STR, "description": _NSTR, "learning_objectives": _NSTR,
        "lecturer_remarks": _NSTR, "topic": _NSTR, "curriculum": {"type": "object"},
        "resource_type": _STR, "type_label": _STR, "module_id": _INT, "verification_status": _STR,
        "is_external": _BOOL, "external_url": _NSTR, "has_file": _BOOL, "mime_type": _NSTR,
        "file_size_bytes": _NINT, "created_at": {"type": "string", "format": "date-time"},
        "updated_at": {"type": "string", "format": "date-time"},
        "view_url": {"type": "string", "description": "Page in Biblion; needs a signed-in user."}}},
    "User": {"type": "object", "properties": {
        "id": _INT, "role": _STR, "full_name": _STR, "department": _REF_NAME,
        "placement": {"type": "object", "description": "Students only.", "properties": {
            "programme": _REF_NAME, "nta_level": _NINT, "semester": _NINT, "academic_year": _NSTR}},
        "email": {"type": "string", "description": "Only with users:identity."},
        "registration_number": {"type": ["string", "null"], "description": "Only with users:identity."}}},
    "WebhookEvent": {"type": "object", "properties": {
        "id": _STR, "event": {"type": "string", "enum": list(EVENTS)},
        "created_at": {"type": "string", "format": "date-time"}, "institution": _NSTR,
        "data": {"type": "object"}}},
}

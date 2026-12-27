"""End-to-end access control: every route, through the real dependency stack.

The role predicates are unit-tested in `test_roles.py`. What this module adds
is the wiring proof: that each route actually carries the tier it should, and
that the JSON API is gated exactly like the pages. A route that silently loses
its dependency would pass every unit test and fail here.
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_SESSION_SECRET = "test-session-secret-value"
_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-workspace-")

# The seeded tiles resolve their links against the core .env, so the config
# directory has to look like a real one for the dashboard to render anything.
Path(_CONFIG_DIR, ".env").write_text("PAPAIA_HOST=https://papaia.test\n", encoding="utf-8")

# Settings are read at import time by the app factory, so the environment has
# to be in place before `app.*` is imported.
os.environ.update(
    OIDC_ISSUER_KC_AUTH="https://kc.test/auth",
    OIDC_ISSUER_KC_TOKEN="https://kc.test/token",
    OIDC_ISSUER_KC_CERTS="https://kc.test/certs",
    MANAGER_ADMIN_ROLE="admin",
    MANAGER_USER_ROLE="user",
    MANAGER_HOST="http://localhost:8120",
    MANAGER_OIDC_CLIENT_SECRET="client-secret",
    MANAGER_SESSION_SECRET=_SESSION_SECRET,
    PAPAIA_CONFIG_DIR=_CONFIG_DIR,
    PAPAIA_WORKSPACE_DIR=_WORKSPACE_DIR,
)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402

_UID = "11111111-1111-1111-1111-111111111111"

# Surfaces reserved for administrators, and the dashboard surfaces every
# authenticated account reaches. Kept as data so a new route is one line.
ADMIN_PAGES = [
    "/addons",
    "/addons/paperless",
    "/addons/paperless/upgrade",
    "/audit",
    "/backup",
    "/catalogs",
    "/collections",
    "/connections",
    "/embedding",
    "/host",
    "/ingest/catalog",
    "/ingest/jobs",
    "/ingest/jobs/handbook",
    "/ingest/jobs/handbook/edit",
    "/ingest/new",
    "/ingest/orphans",
    "/ingest/runs",
    "/ingest/runs/some-run",
    "/ingest/secrets",
    "/jobs",
    "/mail",
    "/mail/server",
    "/models",
    "/outgoing",
    "/rag/overview",
    "/rag/search",
    "/services",
    "/settings/modules",
    "/settings/overlay",
    "/upgrade",
    "/users",
    "/users/roles",
]
ADMIN_PARTIALS = [
    "/partials/addons",
    "/partials/audit",
    "/partials/backup/job-status",
    "/partials/backup/restore-points",
    "/partials/backup/restore-status",
    "/partials/catalogs",
    "/partials/collections",
    "/partials/config/job-status",
    "/partials/connections",
    "/partials/embedding",
    "/partials/embedding/status",
    "/partials/embedding/tree",
    "/partials/embedding/uploads",
    "/partials/host",
    "/partials/ingest/jobs",
    "/partials/ingest/jobs/handbook/files",
    "/partials/ingest/jobs/handbook/overview",
    "/partials/ingest/orphans",
    "/partials/ingest/runs",
    "/partials/ingest/runs/some-run",
    "/partials/ingest/secrets",
    "/partials/jobs",
    "/partials/mail/job-status",
    "/partials/mail/status",
    "/partials/models",
    "/partials/nav/host-indicator",
    "/partials/nav/addon-upgrades",
    "/partials/nav/job-indicator",
    "/partials/nav/upgrade-indicator",
    "/partials/notifications/log",
    "/partials/notifications/status",
    "/partials/services",
    "/partials/nodes",
    "/partials/rag/overview",
    "/partials/upgrade/check",
    "/partials/upgrade/log",
    "/partials/upgrade/nodes",
    "/partials/upgrade/runner",
    "/partials/upgrade/status",
    "/partials/roles",
    "/partials/users",
    # The dashboard itself is open to both roles; only its editor is not.
    "/partials/tiles/edit",
]
ADMIN_APIS = [
    "/api/v1/addons",
    "/api/v1/addons/paperless/rollback-roles",
    "/api/v1/addons/paperless/uninstall-roles",
    "/api/v1/addons/upgrades",
    "/api/v1/audit",
    "/api/v1/audit/export",
    "/api/v1/catalogs",
    "/api/v1/config/modules",
    "/api/v1/config/overlay",
    "/api/v1/config/overlay/librechat",
    "/api/v1/config/overlay/librechat/versions",
    "/api/v1/jobs",
    "/api/v1/maintenance/backup-dir",
    "/api/v1/maintenance/restore-points",
    "/api/v1/models",
    "/api/v1/models/usage",
    "/api/v1/rag/connections",
    "/api/v1/rag/ingest/catalog/defaults",
    "/api/v1/rag/ingest/catalog/raw",
    "/api/v1/rag/ingest/collections",
    "/api/v1/rag/ingest/ingester",
    "/api/v1/rag/ingest/job-runs",
    "/api/v1/rag/ingest/jobs",
    "/api/v1/rag/ingest/jobs/handbook/files",
    "/api/v1/rag/ingest/orphans",
    "/api/v1/rag/ingest/runs?collection=kb",
    "/api/v1/rag/ingest/status",
    "/api/v1/rag/ingest/tree",
    "/api/v1/rag/ingest/secrets",
    "/api/v1/rag/ingest/uploads",
    "/api/v1/rag/quality/gold/kb",
    "/api/v1/stack/groups",
    "/api/v1/stack/runner",
    "/api/v1/tiles",
    "/api/v1/tiles/raw",
    "/api/v1/upgrade/check",
    "/api/v1/upgrade/runner",
    "/api/v1/upgrade/status",
    "/api/v1/roles",
    "/api/v1/roles/sales",
    "/api/v1/users",
    "/api/v1/users/roles",
    f"/api/v1/users/{_UID}/roles",
    f"/api/v1/users/{_UID}/sessions",
]

# Lifecycle control over the core stack. Denial is decided by the dependency, so
# these are asserted without a body and without ever reaching papaia-ctl -- which
# is the point: a route that lost its admin tier would start containers for
# anyone holding a user session.
ADMIN_WRITE_APIS = [
    "/api/v1/stack/groups/start",
    "/api/v1/stack/groups/stop",
    "/api/v1/stack/groups/restart",
    "/api/v1/stack/start",
    "/api/v1/stack/stop",
    "/api/v1/stack/restart",
    "/api/v1/stack/runner/clear",
    "/api/v1/addons/paperless/restart",
    "/api/v1/addons/paperless/remove",
    "/api/v1/addons/paperless/upgrade",
    "/api/v1/addons/paperless/upgrade-plan",
    "/api/v1/addons/paperless/rollback",
    "/api/v1/addons/paperless/uninstall",
    "/api/v1/audit/prune",
    "/api/v1/config/modules/localai/enable",
    "/api/v1/config/modules/localai/disable",
    "/api/v1/config/gateway",
    "/api/v1/config/overlay/librechat/check",
    "/api/v1/config/overlay/librechat/preview",
    "/api/v1/config/overlay/librechat/rollback",
    "/api/v1/maintenance/restore-points/delete",
    "/api/v1/rag/collections",
    "/api/v1/rag/collections/operator-grant",
    "/api/v1/rag/connections",
    "/api/v1/rag/connections/test",
    "/api/v1/rag/connections/default/reset",
    "/api/v1/rag/ingest/catalog/validate",
    "/api/v1/rag/ingest/jobs",
    "/api/v1/rag/ingest/jobs/handbook/disable",
    "/api/v1/rag/ingest/jobs/handbook/enable",
    "/api/v1/rag/ingest/jobs/handbook/run",
    "/api/v1/rag/ingest/jobs/handbook/runs/delete",
    "/api/v1/rag/ingest/jobs/validate",
    "/api/v1/rag/ingest/reload",
    "/api/v1/rag/ingest/runs",
    "/api/v1/rag/ingest/schedule/preview",
    "/api/v1/rag/ingest/uploads",
    "/api/v1/rag/quality/search",
    "/api/v1/rag/quality/gold/kb/run",
    "/api/v1/upgrade",
    "/api/v1/upgrade/check",
    "/api/v1/upgrade/runner/clear",
    "/api/v1/roles",
    "/api/v1/users",
    f"/api/v1/users/{_UID}/password/temporary",
    f"/api/v1/users/{_UID}/password/email",
]
# The status pill sits in the header of every page, so it has to answer for
# both roles even though the page it links to is admin-only.
DASHBOARD_PATHS = ["/", "/partials/tiles", "/partials/service-status"]

# Denials are decided by the dependency, before the handler runs, so every
# path above can be asserted on cheaply. Confirming that an admin gets through
# is different -- it runs the handler. `/api/v1/addons` queries Docker for
# running compose projects, and `/api/v1/jobs` needs the job queue that the
# skipped lifespan never started, so neither is asserted positively here. The
# two maintenance reads only touch the config directory's .env, which this
# module writes, so they are safe to exercise for real.
ADMIN_APIS_SELF_CONTAINED = [
    "/api/v1/audit",
    "/api/v1/audit/export",
    "/api/v1/catalogs",
    "/api/v1/maintenance/backup-dir",
    "/api/v1/maintenance/restore-points",
    # Reads the workspace's compose files and nothing else. An empty workspace
    # yields an empty group list, which is a correct answer, not an error.
    "/api/v1/stack/groups",
    # Both read tiles.yaml out of the config directory this module owns, and
    # seed it on first call the same way the dashboard does.
    "/api/v1/tiles",
    "/api/v1/tiles/raw",
    # Reads the cached check and nothing else. Never having run one is the
    # answer `{"checked": false}`, not an error.
    "/api/v1/upgrade/check",
]


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    get_settings.cache_clear()
    # No `with` block on purpose: skipping the lifespan keeps the job-queue
    # worker thread and the workspace handshake out of these tests.
    yield TestClient(create_app(), follow_redirects=False)
    get_settings.cache_clear()


def _session_cookie(*roles: str) -> str:
    session: dict[str, Any] = {
        "user": {
            "sub": "u-1",
            "preferred_username": "tester",
            "roles": list(roles),
            "exp": int(time.time()) + 3600,
        }
    }
    payload = base64.b64encode(json.dumps(session).encode())
    return TimestampSigner(_SESSION_SECRET).sign(payload).decode()


def _as(client: TestClient, *roles: str) -> TestClient:
    # Every response carries a refreshed session cookie scoped to `testserver`,
    # while `cookies.set` stores a domain-less one. Without clearing first the
    # jar holds both and the stale session is the one that gets sent.
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", _session_cookie(*roles))
    return client


# ---------------------------------------------------------------------------
# Unauthenticated
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [*DASHBOARD_PATHS, *ADMIN_PAGES])
def test_anonymous_navigation_is_redirected_to_login(client: TestClient, path: str) -> None:
    client.cookies.clear()
    response = client.get(path)
    assert response.status_code == 307
    assert response.headers["location"].startswith("/auth/login?next=")


@pytest.mark.parametrize("path", ADMIN_APIS)
def test_anonymous_api_read_is_rejected_401(client: TestClient, path: str) -> None:
    client.cookies.clear()
    assert client.get(path).status_code == 401


@pytest.mark.parametrize(
    "path", [*ADMIN_PARTIALS, "/partials/tiles", "/partials/service-status"]
)
def test_anonymous_htmx_request_is_rejected_401(client: TestClient, path: str) -> None:
    # An XHR cannot follow the cross-origin redirect to Keycloak, so the 401
    # handler must hand HTMX a status it can act on rather than a 307.
    client.cookies.clear()
    assert client.get(path, headers={"HX-Request": "true"}).status_code == 401


def test_health_stays_open(client: TestClient) -> None:
    client.cookies.clear()
    assert client.get("/health").status_code == 200


# ---------------------------------------------------------------------------
# Dashboard: reachable by both roles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("roles", [("user",), ("admin",), ("admin", "user")])
@pytest.mark.parametrize("path", DASHBOARD_PATHS)
def test_dashboard_is_open_to_every_role(
    client: TestClient, roles: tuple[str, ...], path: str
) -> None:
    assert _as(client, *roles).get(path).status_code == 200


def test_account_without_any_known_role_is_denied(client: TestClient) -> None:
    response = _as(client, "offline_access").get("/")
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Administrative surfaces
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ADMIN_PAGES + ADMIN_PARTIALS + ADMIN_APIS)
def test_user_role_is_denied_admin_surfaces(client: TestClient, path: str) -> None:
    assert _as(client, "user").get(path).status_code == 403


@pytest.mark.parametrize("path", ADMIN_WRITE_APIS)
def test_user_role_is_denied_stack_control(client: TestClient, path: str) -> None:
    assert _as(client, "user").post(path, json={}).status_code == 403


@pytest.mark.parametrize("path", ADMIN_WRITE_APIS)
def test_anonymous_is_denied_stack_control(client: TestClient, path: str) -> None:
    client.cookies.clear()
    assert client.post(path, json={}).status_code == 401


# The write lists above only POST. The connections and collections also change state with
# PUT and DELETE, and a lost dependency on either would hand a plain user the ingester's
# connections (and with them an api-key that reaches the whole vector database).
_OTHER_WRITES = [
    ("put", "/api/v1/rag/connections/default", {"fields": {"url": "http://x"}, "etag": "x"}),
    ("delete", "/api/v1/rag/connections/archive?etag=x", None),
    ("put", "/api/v1/rag/collections/finance/roles", {"roles": []}),
    # Settings > Overlay: a lost dependency would hand a plain user the stack's configuration.
    ("put", "/api/v1/config/overlay/librechat", {"content": "", "revision": ""}),
    ("delete", "/api/v1/config/overlay/librechat?revision=", None),
    ("delete", "/api/v1/rag/collections/finance", None),
    # Ingest jobs: the editor's PUT and DELETE, the credentials (a value goes in through
    # PUT), the raw catalog and the defaults.
    ("put", "/api/v1/rag/ingest/jobs/handbook", {"job": {}}),
    ("delete", "/api/v1/rag/ingest/jobs/handbook", None),
    ("delete", "/api/v1/rag/ingest/job-runs/some-run", None),
    ("delete", "/api/v1/rag/ingest/orphans/gone", None),
    ("put", "/api/v1/rag/ingest/secrets/DAV", {"value": "x"}),
    ("delete", "/api/v1/rag/ingest/secrets/DAV", None),
    ("put", "/api/v1/rag/ingest/catalog/raw", {"text": "", "revision": ""}),
    ("put", "/api/v1/rag/ingest/catalog/defaults", {"defaults": {}}),
    # Accounts and roles: a lost dependency here would hand a plain user the realm.
    ("put", f"/api/v1/users/{_UID}/enabled", {"enabled": False}),
    ("put", f"/api/v1/users/{_UID}/roles", {"roles": ["papaia-admin"]}),
    ("delete", f"/api/v1/users/{_UID}/sessions", None),
    ("delete", f"/api/v1/users/{_UID}/sessions/{_UID}", None),
    ("put", "/api/v1/roles/sales", {"description": "", "members": []}),
    ("delete", "/api/v1/roles/sales", None),
]


@pytest.mark.parametrize(("method", "path", "body"), _OTHER_WRITES)
def test_user_role_is_denied_the_put_and_delete_routes_of_the_rag_pages(
    client: TestClient, method: str, path: str, body: object
) -> None:
    assert _as(client, "user").request(method, path, json=body).status_code == 403


@pytest.mark.parametrize(("method", "path", "body"), _OTHER_WRITES)
def test_anonymous_is_denied_the_put_and_delete_routes_of_the_rag_pages(
    client: TestClient, method: str, path: str, body: object
) -> None:
    client.cookies.clear()
    assert client.request(method, path, json=body).status_code == 401


@pytest.mark.parametrize("path", ADMIN_APIS_SELF_CONTAINED)
def test_admin_role_reaches_the_api(client: TestClient, path: str) -> None:
    assert _as(client, "admin").get(path).status_code == 200


# The Users page is a tier above the admin role: a plain administrator is denied it too,
# because Keycloak's user-administration rights belong to the identity role alone and the
# manager acts with the rights of whoever is signed in.
IDENTITY_SURFACES = [
    "/users",
    "/users/roles",
    "/partials/users",
    "/partials/roles",
    "/api/v1/roles",
    "/api/v1/roles/sales",
    "/api/v1/users",
    "/api/v1/users/roles",
    f"/api/v1/users/{_UID}/roles",
    f"/api/v1/users/{_UID}/sessions",
]


@pytest.mark.parametrize("path", IDENTITY_SURFACES)
def test_a_plain_administrator_is_denied_the_users_surfaces(client: TestClient, path: str) -> None:
    assert _as(client, "admin").get(path).status_code == 403


@pytest.mark.parametrize(("method", "path", "body"), _OTHER_WRITES[-6:])
def test_a_plain_administrator_is_denied_the_users_writes(
    client: TestClient, method: str, path: str, body: object
) -> None:
    assert _as(client, "admin").request(method, path, json=body).status_code == 403


@pytest.mark.parametrize("path", [*ADMIN_WRITE_APIS[-4:]])
def test_a_plain_administrator_is_denied_creating_accounts(client: TestClient, path: str) -> None:
    assert _as(client, "admin").post(path, json={"username": "jane"}).status_code == 403


def test_the_identity_role_reaches_the_users_and_roles_pages(client: TestClient) -> None:
    assert _as(client, "papaia-admin").get("/users").status_code == 200
    assert _as(client, "papaia-admin").get("/users/roles").status_code == 200


def test_the_denial_names_the_role_that_is_needed(client: TestClient) -> None:
    response = _as(client, "admin").get("/api/v1/users")
    assert response.status_code == 403
    assert "papaia-admin" in response.json()["detail"]


# The dashboard is the one page both roles reach, so its write path is the one
# place a lost dependency would hand a plain user control over what everybody
# else sees. Asserted on its own rather than through the POST lists above.
@pytest.mark.parametrize("path", ["/api/v1/tiles", "/api/v1/tiles/raw"])
def test_user_role_is_denied_the_tile_write_path(client: TestClient, path: str) -> None:
    assert _as(client, "user").put(path, json={}).status_code == 403


@pytest.mark.parametrize("path", ["/api/v1/tiles", "/api/v1/tiles/raw"])
def test_anonymous_is_denied_the_tile_write_path(client: TestClient, path: str) -> None:
    client.cookies.clear()
    assert client.put(path, json={}).status_code == 401


def test_user_role_is_denied_link_resolution(client: TestClient) -> None:
    """Resolution reads the core .env; a user must not reach it even indirectly."""
    assert _as(client, "user").post("/api/v1/tiles/resolve", json={}).status_code == 403


@pytest.mark.parametrize(
    "path", ["/addons", "/backup", "/catalogs", "/jobs", "/services", "/upgrade"]
)
def test_admin_reaches_the_admin_pages(client: TestClient, path: str) -> None:
    assert _as(client, "admin").get(path).status_code == 200


# The section was called "Maintenance" up to 0.2.0. The redirects answer before
# the role check, so an anonymous request is enough to assert them -- and the
# target still enforces the admin tier on the follow-up request.
@pytest.mark.parametrize(
    ("legacy", "target"),
    [
        ("/maintenance", "/backup"),
        ("/partials/maintenance/restore-points", "/partials/backup/restore-points"),
        ("/partials/maintenance/restore-status", "/partials/backup/restore-status"),
    ],
)
def test_legacy_maintenance_paths_redirect(
    client: TestClient, legacy: str, target: str
) -> None:
    response = client.get(legacy)
    assert response.status_code == 308
    assert response.headers["location"] == target


# ---------------------------------------------------------------------------
# Denial shape: HTML for navigations, JSON for the API
# ---------------------------------------------------------------------------


def test_denied_page_renders_html(client: TestClient) -> None:
    response = _as(client, "user").get("/addons")
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "Access denied" in response.text


def test_denied_api_call_stays_json(client: TestClient) -> None:
    response = _as(client, "user").get("/api/v1/catalogs")
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"]


# ---------------------------------------------------------------------------
# Tile visibility is enforced in the response, not in CSS
# ---------------------------------------------------------------------------


def test_restricted_tiles_are_absent_from_a_user_response(client: TestClient) -> None:
    user_body = _as(client, "user").get("/partials/tiles").text
    admin_body = _as(client, "admin").get("/partials/tiles").text

    # Seeded defaults: LibreChat is open to all, Keycloak is admin-only.
    assert "LibreChat" in user_body
    assert "Keycloak" not in user_body, "an admin-only tile must not reach a user at all"
    assert "Keycloak" in admin_body

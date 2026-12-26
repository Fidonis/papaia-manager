"""The page "Outside access": the allow lists of the exit, and the services past it."""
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
import yaml

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-outgoing-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-outgoing-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.core import outgoing  # noqa: E402
from app.main import create_app  # noqa: E402

EXIT: dict[str, Any] = {
    "format": "papaia.egress/1",
    "sources": [
        {
            "name": "papaia-rag",
            "alias": "egress-papaia-rag",
            "allow": [{"host": "cloud.example.org", "ports": [443, 8443]}],
            "internal": ["10.20.30.0/24"],
        },
        {
            "name": "erp",
            "alias": "egress-erp",
            "allow": [{"host": "2001:db8::1", "ports": [443]}],
            "internal": [],
        },
    ],
    "protected": [{"name": "payroll", "hosts": ["10.9.9.9"], "ports": []}],
    "upstream": {"host": "proxy.example.org", "port": 3128, "user": "svc-secret", "no_proxy": []},
}


class Site:
    """A workspace and a config directory with a small core and add-ons."""

    def __init__(self, root: Path) -> None:
        self.config, self.workspace = root / "config", root / "workspace"
        self.env = "COMPOSE_PROFILES=chat,egress,rag\nCOMPOSE_PROJECT_NAME=pap\nDOCKER_NETWORK=pn\n"
        self.write(self.config / ".env", self.env)
        self.core = self.workspace / "papaia" / "src"
        self.compose(
            self.core / "docker-compose.yml",
            {
                "include": ["./all.yml"],
                "networks": {"papaia-net": {"driver": "bridge", "name": "${DOCKER_NETWORK}"}},
            },
        )
        self.compose(
            self.core / "all.yml",
            {
                "services": {
                    "chat": self.service("chat", "chat", ["papaia-net", "inner"]),
                    "papaia-egress": self.service("egress", "egress", ["exit"]),
                    "qdrant": self.service("rag", "rag", ["inner"]),
                    "init": {**self.service("rag", "rag", []), "network_mode": "none"},
                    "off": self.service("voice", "voice", ["papaia-net"]),
                },
                "networks": {"exit": {}, "inner": {"internal": True}},
            },
        )
        self.addons: list[dict[str, Any]] = []

    @staticmethod
    def write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def compose(self, path: Path, document: dict[str, Any]) -> None:
        self.write(path, yaml.safe_dump(document))

    @staticmethod
    def service(module: str, profile: str, networks: list[str]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "labels": {"de.fidonis.module": f"papaia-{module}"},
            "profiles": [profile],
        }
        return {**body, "networks": networks} if networks else body

    def addon(self, name: str, document: dict[str, Any], *, active: bool = True) -> Path:
        path = self.workspace / "addons" / name
        self.compose(path / "docker-compose.yml", document)
        self.addons.append({"name": name, "project": name, "path": str(path), "active": active})
        self.compose(self.config / "deployment.yaml", {"addons": self.addons})
        return path

    def override(self, name: str, document: dict[str, Any]) -> None:
        self.compose(self.config / "overrides" / name, document)

    def exit(self, document: object) -> None:
        self.write(self.config / outgoing.CONFIG_FILE, json.dumps(document))

    def direct(self) -> dict[str, tuple[str, ...]]:
        view = outgoing.read_direct(str(self.config), str(self.workspace))
        assert view.unread == ()
        return {m.module: m.services for m in view.modules}


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


# ── the exit ────────────────────────────────────────────────────────────────


def test_the_allow_lists_are_read_as_the_proxy_has_them(site: Site) -> None:
    site.exit(EXIT)
    found = outgoing.read_exit(str(site.config))
    assert found.state == "ok"
    assert found.sources == (
        outgoing.Source("erp", ("[2001:db8::1]:443",), ()),
        outgoing.Source(
            "papaia-rag", ("cloud.example.org:443", "cloud.example.org:8443"), ("10.20.30.0/24",)
        ),
    )
    assert found.protected == (outgoing.Protected("payroll", ("10.9.9.9",)),)
    assert found.upstream == "proxy.example.org:3128"


def test_without_a_file_there_is_no_list(site: Site) -> None:
    assert outgoing.read_exit(str(site.config)).state == "absent"


@pytest.mark.parametrize(
    "document",
    [
        [],
        {},
        {**EXIT, "format": "papaia.egress/2"},
        {**EXIT, "sources": [{"name": "erp"}]},
        {**EXIT, "sources": [*EXIT["sources"], {"name": "x", "allow": "all", "internal": []}]},
        {**EXIT, "protected": None},
    ],
)
def test_a_list_that_is_not_understood_is_not_shown_in_part(site: Site, document: object) -> None:
    site.exit(document)
    assert outgoing.read_exit(str(site.config)) == outgoing.Exit("unreadable")


# ── the networks ────────────────────────────────────────────────────────────


def test_a_service_on_an_open_network_is_named_and_a_closed_one_is_not(site: Site) -> None:
    """The exit itself, a service on internal networks, one without a network and one whose
    profile is off are not in the list."""
    assert site.direct() == {"chat": ("chat",)}


def test_an_override_can_open_a_service(site: Site) -> None:
    site.override(
        "docker-compose.erp.override.yml",
        {
            "services": {"qdrant": {"networks": {"erp-net": {}}}},
            "networks": {"erp-net": {"external": True}},
        },
    )
    assert site.direct() == {"chat": ("chat",), "rag": ("qdrant",)}


def test_a_file_that_repeats_a_network_does_not_open_it(site: Site) -> None:
    # The generated address ranges name every network again, without `internal` and
    # nor the name another file gives it.
    overrides = site.config / "overrides"
    own = {"pap-rag-work": {"name": "pap-rag-work", "internal": True}}
    site.compose(
        overrides / "docker-compose.rag-net.override.yml",
        {"services": {"qdrant": {"networks": ["pap-rag-work"]}}, "networks": own},
    )
    ipam = {"ipam": {"config": [{"subnet": "10.1.0.0/24"}]}}
    site.compose(
        overrides / "docker-compose.subnet-pool.override.yml",
        {"networks": {"inner": ipam, "pap-rag-work": ipam, "exit": None}},
    )
    view = outgoing.read_direct(str(site.config), str(site.workspace))
    assert [(d.module, d.services) for d in view.modules] == [("chat", ("chat",))]


def test_a_file_that_says_a_network_is_not_internal_opens_it(site: Site) -> None:
    site.compose(
        site.config / "overrides" / "docker-compose.own.yml",
        {"networks": {"inner": {"internal": False}}},
    )
    view = outgoing.read_direct(str(site.config), str(site.workspace))
    assert ("rag", ("qdrant",)) in [(d.module, d.services) for d in view.modules]


@pytest.mark.parametrize("off", [{"deploy": {"replicas": 0}}, {"scale": 0}])
def test_a_service_without_a_container_is_not_named(site: Site, off: dict[str, Any]) -> None:
    site.compose(site.config / "overrides" / "docker-compose.own.yml", {"services": {"chat": off}})
    assert outgoing.read_direct(str(site.config), str(site.workspace)).modules == ()


def test_a_network_an_add_on_creates_as_internal_stays_closed(site: Site) -> None:
    site.addon(
        "erp",
        {
            "services": {"erp": {"networks": ["egress"]}},
            "networks": {"egress": {"name": "${PAPAIA_PROJECT:-pap}-erp-egress", "internal": True}},
        },
    )
    site.override(
        "docker-compose.erp.override.yml",
        {
            "services": {"qdrant": {"networks": {"pap-erp-egress": {}}}},
            "networks": {"pap-erp-egress": {"external": True}},
        },
    )
    assert site.direct() == {"chat": ("chat",)}


def test_add_ons_count_by_their_own_networks(site: Site) -> None:
    site.addon("open", {"services": {"web": {}, "tool": {"network_mode": "host"}}})
    site.addon("off", {"services": {"web": {}}}, active=False)
    site.addon(
        "joined",
        {
            "services": {"app": {"networks": ["core"]}},
            "networks": {"core": {"name": "${DOCKER_NETWORK}", "external": True}},
        },
    )
    assert site.direct() == {"chat": ("chat",), "joined": ("app",), "open": ("tool", "web")}


def test_a_generated_file_of_an_add_on_can_open_its_service(site: Site) -> None:
    site.addon(
        "erp", {"services": {"erp": {"networks": ["in"]}}, "networks": {"in": {"internal": True}}}
    )
    assert "erp" not in site.direct()
    site.override(
        "addons/docker-compose.erp-join.override.yml",
        {
            "services": {"erp": {"networks": {"pn": {}}}},
            "networks": {"pn": {"external": True}},
        },
    )
    assert site.direct()["erp"] == ("erp",)


def test_a_network_that_is_internal_only_by_a_variable_counts_as_open(site: Site) -> None:
    site.addon(
        "erp",
        {
            "services": {"erp": {"networks": ["in"]}},
            "networks": {"in": {"internal": "${CLOSED:-true}"}},
        },
    )
    assert site.direct()["erp"] == ("erp",)


def test_a_service_only_an_override_brings_is_named(site: Site) -> None:
    site.override(
        "docker-compose.own.yml",
        {
            "services": {
                "tunnel": {"image": "tunnel:1"},
                "later": {"image": "later:1", "profiles": ["voice"]},
                # Only settings of a service of a profile that is off, and of none at all.
                "off": {"image": "voice:2"},
                "ghost": {"environment": {"A": "1"}},
            }
        },
    )
    assert site.direct() == {"chat": ("chat",), "other": ("tunnel",)}


@pytest.mark.parametrize("tag", ["!reset []", "!override [exit]"])
def test_the_merge_tags_of_compose_take_back_what_a_file_said(site: Site, tag: str) -> None:
    # `qdrant` is on the internal network; the override takes it off that.
    site.write(
        site.config / "overrides" / "docker-compose.own.yml",
        f"services:\n  qdrant:\n    networks: {tag}\n",
    )
    assert site.direct()["rag"] == ("qdrant",)


def test_an_override_can_close_a_service_with_a_merge_tag(site: Site) -> None:
    site.write(
        site.config / "overrides" / "docker-compose.own.yml",
        "services:\n  chat:\n    networks: !override [inner]\n",
    )
    assert site.direct() == {}


def test_without_a_network_the_default_one_counts_by_its_name(site: Site) -> None:
    site.addon(
        "erp",
        {
            "services": {"erp": {}},
            "networks": {"default": {"name": "erp-closed", "internal": True}},
        },
    )
    assert "erp" not in site.direct()


def test_a_file_that_cannot_be_read_is_reported(site: Site) -> None:
    site.write(site.config / "overrides" / "broken.yml", "a: [")
    view = outgoing.read_direct(str(site.config), str(site.workspace))
    assert view.unread == ("broken.yml",)
    empty = outgoing.read_direct(str(site.config), str(site.workspace / "nowhere"))
    assert empty.modules == () and len(empty.unread) == 2


# ── the page ────────────────────────────────────────────────────────────────


@pytest.fixture
def client(site: Site, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("PAPAIA_CONFIG_DIR", str(site.config))
    monkeypatch.setenv("PAPAIA_WORKSPACE_DIR", str(site.workspace))
    get_settings.cache_clear()
    with TestClient(create_app(), follow_redirects=False) as test_client:
        yield test_client
    get_settings.cache_clear()


def _page(client: TestClient, role: str = "admin", language: str = "de") -> Any:
    session = {
        "user": {
            "sub": "11111111-1111-1111-1111-111111111111",
            "preferred_username": "alice",
            "roles": [role],
            "exp": int(time.time()) + 3600,
        }
    }
    payload = base64.b64encode(json.dumps(session).encode())
    cookie = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", cookie)
    return client.get("/outgoing", headers={"Accept-Language": language})


def test_the_page_shows_both_halves(site: Site, client: TestClient) -> None:
    site.exit(EXIT)
    answer = _page(client)
    assert answer.status_code == 200
    html = answer.text
    assert "Zugriff nach außen" in html
    assert "cloud.example.org:8443" in html and "10.20.30.0/24" in html
    assert 'id="outgoing-direct"' in html and "<code>chat</code>" in html
    assert 'id="outgoing-protected"' in html and "payroll" in html
    # The user name at the company's proxy is nobody's business here.
    assert "proxy.example.org:3128" in html and "svc-secret" not in html


def test_the_page_says_when_a_half_is_missing(site: Site, client: TestClient) -> None:
    assert 'id="outgoing-exit-absent"' in _page(client).text
    site.exit({})
    site.write(site.config / "overrides" / "broken.yml", "a: [")
    html = _page(client).text
    assert 'id="outgoing-exit-unreadable"' in html and 'id="outgoing-sources"' not in html
    assert 'id="outgoing-unread"' in html and "broken.yml" in html


def test_the_page_is_for_administrators(client: TestClient) -> None:
    assert _page(client, role="user").status_code == 403

"""The module catalog: versions from the suite bill of materials, state from the platform catalog.

The bill of materials (`compat/suite-<VERSION>.yaml` of the core checkout) says which modules
the suite ships and in which version; the platform catalog (`platform/services.json`, read with
the kit's reader) says which of them are installed and whether they run. A module of the bill
of materials without a catalog entry is "available": it can be installed from the catalog,
nothing has to be copied out of a module repository (PLT-31-A1, FLO-49-A1).
"""
from __future__ import annotations

import base64
import copy
import json
import os
import tempfile
import time
from collections.abc import Iterator
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-modules-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-modules-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402
from papaia_kit.catalog import content_hash  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.core import module_catalog  # noqa: E402
from app.main import create_app  # noqa: E402

_KEY = ec.generate_private_key(ec.SECP256R1())
_OTHER_KEY = ec.generate_private_key(ec.SECP256R1())
_SUITE = "1.10.0"
_MODULES = {"papaia-studio": "0.2.0", "papaia-data": "0.1.0", "papaia-flow": "0.1.0",
            "papaia-assist": "0.1.0"}


def _repo(name: str, role: str, version: str) -> dict[str, Any]:
    repo: dict[str, Any] = {
        "name": name,
        "role": role,
        "version": version,
        "tag": f"v{version}",
        "commit": "0" * 40,
        "containers": 1,
    }
    # Since core 1.10.1 every repo that vendors the kit names its kit release, as the core
    # writes it (`compat/suite-1.11.1.yaml`); the core and the kit repo carry none.
    if role in ("manager", "module", "addon"):
        repo["kit"] = {"version": "0.1.0", "renders_ui": True}
    repo["images"] = []
    return repo


def _bom(modules: dict[str, str] = _MODULES, *, suite: str = _SUITE) -> dict[str, Any]:
    public = _KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return {
        "schema": "papaia.suite-bom/1",
        "suite": suite,
        "scope": "delivery",
        "created": "2026-11-21T10:00:00Z",
        "contract_generation": {"min": 1, "current": 13},
        "signing_key": {
            "algorithm": "ecdsa-p256-sha256",
            "fingerprint": "sha256:" + "0" * 64,
            "public_key": public,
        },
        "repos": [
            _repo("papaia", "core", suite),
            _repo("papaia-manager", "manager", "1.8.0"),
            *(_repo(name, "module", version) for name, version in modules.items()),
            _repo("papaia-kit", "kit", "0.1.0"),
        ],
        "totals": {"containers": 7, "images": 0},
    }


def write_bom(
    workspace: Path,
    bom: dict[str, Any] | None = None,
    *,
    key: ec.EllipticCurvePrivateKey = _KEY,
    pin_key: bool = True,
    sign: bool = True,
) -> Path:
    core = workspace / "papaia"
    (core / "compat").mkdir(parents=True, exist_ok=True)
    (core / "VERSION").write_text(_SUITE + "\n", encoding="utf-8")
    raw = yaml.safe_dump(bom if bom is not None else _bom(), sort_keys=False).encode()
    path = core / "compat" / f"suite-{_SUITE}.yaml"
    path.write_bytes(raw)
    if sign:
        signature = key.sign(raw, ec.ECDSA(hashes.SHA256()))
        (core / "compat" / f"suite-{_SUITE}.yaml.sig").write_text(
            base64.b64encode(signature).decode() + "\n", encoding="utf-8"
        )
    if pin_key:
        (core / "compat" / "release-key.pub").write_bytes(
            _KEY.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
    return path


def _example_catalog() -> dict[str, Any]:
    source = resources.files("papaia_kit").joinpath(
        "_data/contract/examples/platform-services.example.json"
    )
    document: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
    return document


def write_catalog(config: Path, states: dict[str, str]) -> Path:
    """The example catalog with only the given providers' ui entries, in the given state."""
    document = _example_catalog()
    services = []
    for entry in document["services"]:
        if entry["kind"] == "ui" and entry["provider"] in states:
            entry = copy.deepcopy(entry)
            entry["state"] = states[entry["provider"]]
            entry.pop("content_hash", None)
            entry["content_hash"] = content_hash(entry)
            services.append(entry)
        elif not entry["provider"].startswith("papaia-"):
            services.append(entry)
    document["services"] = services
    path = config / "platform" / "services.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    workspace, config = tmp_path / "workspace", tmp_path / "config"
    (config / "manager").mkdir(parents=True)
    workspace.mkdir()
    module_catalog.reset_readers()
    return workspace, config


def _by_name(view: module_catalog.ModuleCatalog) -> dict[str, module_catalog.Module]:
    return {m.name: m for m in view.modules}


# -- the four modules ------------------------------------------------------------------


def test_nothing_installed_shows_every_module_of_the_suite_as_available(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.suite == _SUITE
    assert view.bom.verified is True
    assert view.bom.error is None
    found = _by_name(view)
    assert list(found) == ["papaia-studio", "papaia-data", "papaia-flow", "papaia-assist"]
    assert {m.state for m in found.values()} == {"available"}
    assert {n: m.version for n, m in found.items()} == _MODULES
    assert [m.title["en"] for m in found.values()] == ["Studio", "Data", "Flow", "Assistant"]
    assert all(m.url is None for m in found.values())


def test_installed_modules_show_their_state_and_the_running_ones_a_link(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace)
    write_catalog(config, {"papaia-flow": "running", "papaia-data": "stopped"})
    found = _by_name(module_catalog.read_catalog(str(workspace), str(config)))
    assert found["papaia-flow"].state == "running"
    assert found["papaia-flow"].url == "https://flow.example.org/"
    assert found["papaia-flow"].installed_version == "2.0.0"
    assert found["papaia-flow"].version == "0.1.0"
    assert found["papaia-data"].state == "stopped"
    assert found["papaia-data"].url is None
    assert found["papaia-studio"].state == "available"
    assert found["papaia-assist"].state == "available"


def test_a_removed_bundle_goes_back_to_available(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace)
    path = write_catalog(config, {"papaia-flow": "running"})
    assert _by_name(module_catalog.read_catalog(str(workspace), str(config)))[
        "papaia-flow"
    ].state == "running"
    write_catalog(config, {})
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    module_catalog.reset_readers()
    assert _by_name(module_catalog.read_catalog(str(workspace), str(config)))[
        "papaia-flow"
    ].state == "available"


def test_an_invalid_catalog_keeps_the_last_valid_one(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace)
    path = write_catalog(config, {"papaia-flow": "running"})
    module_catalog.read_catalog(str(workspace), str(config))
    path.write_text('{"format": "papaia.platform-services/1", "unknown": 1}', encoding="utf-8")
    view = module_catalog.read_catalog(str(workspace), str(config), refresh=True)
    assert _by_name(view)["papaia-flow"].state == "running"
    assert view.catalog_error is not None


# -- the bill of materials -------------------------------------------------------------


def test_a_changed_bill_of_materials_is_refused(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    path = write_bom(workspace)
    path.write_bytes(path.read_bytes().replace(b"0.2.0", b"9.9.9"))
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.modules == ()
    assert view.bom.verified is False
    assert view.bom.error == "signature"


def test_a_signature_of_another_key_is_refused(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, key=_OTHER_KEY)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.modules == ()
    assert view.bom.error == "signature"


def test_without_a_pinned_key_versions_show_as_not_verified(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, pin_key=False)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.verified is False
    assert view.bom.error is None
    assert len(view.modules) == 4


def test_the_kit_of_each_repo_is_part_of_the_bill_of_materials(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    bom = _bom()
    assert all("kit" in r for r in bom["repos"] if r["role"] in ("manager", "module"))
    write_bom(workspace, bom)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.error is None
    assert view.bom.verified is True
    assert {m.name: m.version for m in view.modules} == _MODULES


def test_a_bill_of_materials_without_kit_entries_is_still_read(dirs: tuple[Path, Path]) -> None:
    # Suite 1.10.0 and older name no kit release.
    workspace, config = dirs
    bom = _bom()
    for repo in bom["repos"]:
        repo.pop("kit", None)
    write_bom(workspace, bom)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.error is None
    assert len(view.modules) == 4


def test_without_a_bill_of_materials_there_is_no_module(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.modules == ()
    assert view.bom.error == "missing"


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.update(schema="papaia.suite-bom/2"),
        lambda b: b.update(suite="1.9.0"),
        lambda b: b.update(extra=True),
        lambda b: b["repos"].append({"name": "Bad Name", "role": "module", "version": "1"}),
        lambda b: b["repos"][2].update(version="1.0; rm"),
        lambda b: b["repos"][2].update(unknown=True),
        lambda b: b.update(repos="papaia-flow"),
    ],
)
def test_a_malformed_bill_of_materials_is_refused(dirs: tuple[Path, Path], change: Any) -> None:
    workspace, config = dirs
    bom = _bom()
    change(bom)
    write_bom(workspace, bom)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.modules == ()
    assert view.bom.error == "invalid"


def test_an_oversized_bill_of_materials_is_refused(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    path = write_bom(workspace, sign=False, pin_key=False)
    path.write_bytes(b"#" * (module_catalog.MAX_BOM_BYTES + 1))
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.error == "invalid"


def test_a_version_file_cannot_point_outside_compat(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace)
    (workspace / "papaia" / "VERSION").write_text("../../etc/passwd\n", encoding="utf-8")
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.error == "missing"
    assert view.modules == ()


@pytest.mark.parametrize("version", [f"{_SUITE}-rc.2", f"{_SUITE}-rc1"])
def test_a_pre_release_core_has_the_modules_of_the_suite_it_is_a_candidate_of(
    dirs: tuple[Path, Path], version: str
) -> None:
    workspace, config = dirs
    write_bom(workspace)
    (workspace / "papaia" / "VERSION").write_text(version + "\n", encoding="utf-8")
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom == module_catalog.BomStatus(suite=_SUITE, verified=True, error=None)
    assert {m.name: m.version for m in view.modules} == _MODULES
    assert all(m.installable for m in view.modules)


def test_the_list_of_a_pre_release_core_is_verified_like_any_other(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    path = write_bom(workspace)
    (workspace / "papaia" / "VERSION").write_text(f"{_SUITE}-rc.2\n", encoding="utf-8")
    path.write_bytes(path.read_bytes() + b"\n")
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert (view.bom.error, view.modules) == ("signature", ())
    path.unlink()
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert (view.bom.suite, view.bom.error) == (_SUITE, "missing")


# -- HTTP ------------------------------------------------------------------------------


_CSRF = "test-csrf-token-value"


@pytest.fixture
def client(dirs: tuple[Path, Path]) -> Iterator[TestClient]:
    workspace, config = dirs
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(config), "papaia_workspace_dir": str(workspace)}
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()


def _as(client: TestClient, *roles: str) -> TestClient:
    session = {
        "user": {
            "sub": "u-1",
            "preferred_username": "dora",
            "roles": list(roles),
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    return client


def test_the_api_lists_the_modules_for_an_administrator(
    client: TestClient, dirs: tuple[Path, Path]
) -> None:
    workspace, config = dirs
    write_bom(workspace)
    write_catalog(config, {"papaia-flow": "running"})
    response = _as(client, "admin").get("/api/v1/modules")
    assert response.status_code == 200
    body = response.json()
    assert body["bom"] == {"suite": _SUITE, "verified": True, "error": None}
    flow = next(m for m in body["modules"] if m["name"] == "papaia-flow")
    assert flow == {
        "name": "papaia-flow",
        "title": "Flow",
        "description": "",
        "version": "0.1.0",
        "installed_version": "2.0.0",
        "state": "running",
        "url": "https://flow.example.org/",
        "admin_url": "https://flow.example.org/admin",
        "state_text": None,
        "core_profile": False,
        "installable": False,
        "listed_in": None,
    }


def test_the_api_refuses_a_dashboard_user(client: TestClient, dirs: tuple[Path, Path]) -> None:
    write_bom(dirs[0])
    assert _as(client, "user").get("/api/v1/modules").status_code == 403


def test_the_page_renders_the_catalog_in_german(
    client: TestClient, dirs: tuple[Path, Path]
) -> None:
    workspace, config = dirs
    write_bom(workspace)
    write_catalog(config, {"papaia-data": "stopped"})
    response = _as(client, "admin").get("/modules", headers={"Accept-Language": "de"})
    assert response.status_code == 200
    text = response.text
    assert "<title>Module – Manager" in text
    for title in ("Studio", "Data", "Flow", "Assistant"):
        assert title in text
    assert "verfügbar" in text
    assert "nicht erreichbar" in text
    assert "0.2.0" in text


# -- a module the core runs as a profile of its own ----------------------------------------


_WITH_ME = {"papaia-me": "0.2.0", **_MODULES}


def _core_env(config: Path, profiles: str, **extra: str) -> None:
    lines = [f"COMPOSE_PROFILES={profiles}", *(f"{k}={v}" for k, v in extra.items())]
    (config / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_my_area_is_installed_while_the_core_profile_me_is_on(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_ME))
    _core_env(config, "keycloak,me,work", ME_PUBLIC_URL="https://me.example.org")
    me = _by_name(module_catalog.read_catalog(str(workspace), str(config)))["papaia-me"]
    assert me.state == "installed"
    assert me.core_profile is True
    assert me.installable is False
    assert me.title == {"de": "Mein Bereich", "en": "My area"}
    assert me.version == "0.2.0"
    # The core pins the image from this list, so the list's version is what runs.
    assert me.installed_version == "0.2.0"
    assert me.url == "https://me.example.org"
    assert module_catalog.state_sentence(me) is None


def test_my_area_has_no_link_without_a_usable_address(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_ME))
    unusable = ("", "javascript:alert(1)", "https://user:secret@me.example.org", "me.example.org")
    for address in unusable:
        _core_env(config, "me", ME_PUBLIC_URL=address)
        me = _by_name(module_catalog.read_catalog(str(workspace), str(config)))["papaia-me"]
        assert me.state == "installed"
        assert me.url is None, address


def test_my_area_is_available_while_the_profile_is_off_but_not_installable_as_an_add_on(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_ME))
    _core_env(config, "keycloak,work")
    me = _by_name(module_catalog.read_catalog(str(workspace), str(config)))["papaia-me"]
    assert me.state == "available"
    assert me.core_profile is False
    assert me.installable is False


# -- the workplace, a core profile since core 1.12.0 -----------------------------------------

_WITH_WORK = {"papaia-me": "0.2.1", "papaia-work": "0.2.0"}
_WORK_IN_THE_ENV = "https://work.core.example.org"


def _add_core_entry(
    config: Path, profile: str, state: str, *, admin_url: str | None = None
) -> None:
    """Adds the catalog entry a core of 1.12.0 and newer writes for its profile `profile`:
    provider `core:<profile>`, one user interface of the same id."""
    path = config / "platform" / "services.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["services"] = [e for e in document["services"] if e["id"] != profile]
    ui: dict[str, Any] = {
        "id": profile,
        "title": {"de": "Arbeitsplatz", "en": "Workplace"},
        "icon": profile,
        "order": 15,
        "public_url": f"https://{profile}.example.org/",
        "visible_for_roles": [],
        "opens_in": "same_tab",
    }
    if admin_url is not None:
        ui["targets"] = {"admin": {"pattern": admin_url}}
        ui["admin_url"] = admin_url
    entry: dict[str, Any] = {
        "id": profile,
        "provider": f"core:{profile}",
        "version": "1.12.0",
        "kind": "ui",
        "state": state,
        "trust": "platform",
        "title": {"de": "Arbeitsplatz", "en": "Workplace"},
        "description": {"de": "Alles an einem Ort.", "en": "Everything in one place."},
        "identity": ["person"],
        "ui": [ui],
    }
    entry["content_hash"] = content_hash(entry)
    document["services"].append(entry)
    path.write_text(json.dumps(document), encoding="utf-8")


def test_the_workplace_is_installed_while_the_core_profile_work_is_on(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_WORK))
    _core_env(config, "keycloak,me,work", WORK_PUBLIC_URL=_WORK_IN_THE_ENV)
    work = _by_name(module_catalog.read_catalog(str(workspace), str(config)))["papaia-work"]
    assert work.state == "installed"
    assert work.core_profile is True
    assert work.installable is False
    assert work.title == {"de": "Arbeitsplatz", "en": "Workplace"}
    assert work.version == work.installed_version == "0.2.0"
    assert work.url == _WORK_IN_THE_ENV
    assert module_catalog.state_sentence(work) is None


def test_a_core_profile_takes_title_state_and_links_from_the_cores_catalog_entry(
    dirs: tuple[Path, Path],
) -> None:
    """The core of 1.12.0 lists the workplace as `work` with provider `core:work`, and Mein
    Bereich as `me` with provider `core:me`. No entry of provider `papaia-work` exists."""
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_WORK))
    write_catalog(config, {})
    _add_core_entry(config, "work", "running", admin_url="/admin/integrations")
    _core_env(config, "keycloak,me,work", WORK_PUBLIC_URL=_WORK_IN_THE_ENV)
    found = _by_name(module_catalog.read_catalog(str(workspace), str(config)))
    work = found["papaia-work"]
    assert work.state == "running"
    assert work.core_profile is True
    assert work.installable is False
    assert work.title == {"de": "Arbeitsplatz", "en": "Workplace"}
    assert work.description == {"de": "Alles an einem Ort.", "en": "Everything in one place."}
    # The module's version is the list's; the entry carries the core's version.
    assert work.version == work.installed_version == "0.2.0"
    assert work.url == "https://work.example.org/"
    assert work.admin_url == "https://work.example.org/admin/integrations"
    me = found["papaia-me"]
    assert (me.state, me.core_profile, me.url) == ("running", True, "https://me.example.org/")


def test_a_stopped_core_profile_keeps_its_row_without_links_and_is_not_offered(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_WORK))
    write_catalog(config, {})
    _add_core_entry(config, "work", "stopped", admin_url="/admin/integrations")
    _core_env(config, "me,work", WORK_PUBLIC_URL=_WORK_IN_THE_ENV)
    work = _by_name(module_catalog.read_catalog(str(workspace), str(config)))["papaia-work"]
    assert (work.state, work.url, work.admin_url) == ("stopped", None, None)
    assert work.core_profile is True
    assert work.installable is False
    assert "Workplace" in (module_catalog.state_sentence(work) or "")


def test_the_workplace_is_never_installable_as_an_add_on(dirs: tuple[Path, Path]) -> None:
    """A core without the profile `work` (before 1.12.0) shows it as available, but its source
    is the core's compose file: no Install button."""
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_WORK))
    _core_env(config, "keycloak,me")
    work = _by_name(module_catalog.read_catalog(str(workspace), str(config)))["papaia-work"]
    assert work.state == "available"
    assert work.core_profile is False
    assert work.installable is False


# -- modules an earlier suite listed and this one leaves out ---------------------------------

# Suite 1.12.0 leaves out Data, Flow and the assistant, which suite 1.11.1 listed; Studio was in
# no signed list. The tests' suite is 1.10.0, so the earlier lists are older still.
_CURRENT = {"papaia-me": "0.2.1"}


def write_earlier(
    workspace: Path,
    suite: str,
    modules: dict[str, str],
    *,
    key: ec.EllipticCurvePrivateKey = _KEY,
    sign: bool = True,
) -> None:
    """An earlier signed list next to the current one, as the core checkout keeps them."""
    compat = workspace / "papaia" / "compat"
    compat.mkdir(parents=True, exist_ok=True)
    raw = yaml.safe_dump(_bom(modules, suite=suite), sort_keys=False).encode()
    (compat / f"suite-{suite}.yaml").write_bytes(raw)
    if sign:
        signature = key.sign(raw, ec.ECDSA(hashes.SHA256()))
        (compat / f"suite-{suite}.yaml.sig").write_text(
            base64.b64encode(signature).decode() + "\n", encoding="utf-8"
        )


def test_modules_an_earlier_list_names_follow_the_suite_with_the_newest_such_list(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_CURRENT))
    write_earlier(workspace, "1.9.1", {"papaia-me": "0.2.0", "papaia-data": "0.1.0",
                                       "papaia-flow": "0.1.0"})
    write_earlier(workspace, "1.9.0", {"papaia-data": "0.0.9", "papaia-assist": "0.0.5"})
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert [(m.name, m.version, m.listed_in) for m in view.modules] == [
        ("papaia-me", "0.2.1", None),
        ("papaia-data", "0.1.0", "1.9.1"),
        ("papaia-flow", "0.1.0", "1.9.1"),
        ("papaia-assist", "0.0.5", "1.9.0"),
    ]
    left_out = [m for m in view.modules if m.listed_in is not None]
    assert {m.state for m in left_out} == {"available"}
    # Never offered for install: the suite's list does not hold their images.
    assert not any(m.installable for m in left_out)
    assert all(m.title for m in left_out)


def test_a_left_out_module_shows_its_state_from_the_catalog(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_CURRENT))
    write_earlier(workspace, "1.9.1", {"papaia-flow": "0.1.0", "papaia-data": "0.1.0"})
    write_catalog(config, {"papaia-flow": "running", "papaia-data": "stopped"})
    found = _by_name(module_catalog.read_catalog(str(workspace), str(config)))
    flow, data = found["papaia-flow"], found["papaia-data"]
    assert (flow.state, flow.listed_in, flow.installed_version) == ("running", "1.9.1", "2.0.0")
    assert flow.url == "https://flow.example.org/"
    assert flow.admin_url == "https://flow.example.org/admin"
    assert (data.state, data.url, data.installable) == ("stopped", None, False)


def test_only_earlier_lists_that_verify_against_the_pinned_key_count(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_CURRENT))
    write_earlier(workspace, "1.9.3", {"papaia-flow": "0.1.3"}, key=_OTHER_KEY)
    write_earlier(workspace, "1.9.2", {"papaia-assist": "0.1.2"}, sign=False)
    write_earlier(workspace, "1.9.1", {"papaia-data": "0.1.1"})
    compat = workspace / "papaia" / "compat"
    # A list that cannot be read, one of a later suite and one of a pre-release are left alone.
    (compat / "suite-1.9.4.yaml").write_bytes(b"not: [a, list")
    (compat / "suite-1.9.4.yaml.sig").write_text("AAAA\n", encoding="utf-8")
    write_earlier(workspace, "1.11.0", {"papaia-studio": "0.3.0"})
    raw = yaml.safe_dump(_bom({"papaia-studio": "0.2.0"}, suite="1.9.5-rc.1")).encode()
    (compat / "suite-1.9.5-rc.1.yaml").write_bytes(raw)
    (compat / "suite-1.9.5-rc.1.yaml.sig").write_text(
        base64.b64encode(_KEY.sign(raw, ec.ECDSA(hashes.SHA256()))).decode(), encoding="utf-8"
    )
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert [(m.name, m.listed_in) for m in view.modules] == [
        ("papaia-me", None),
        ("papaia-data", "1.9.1"),
    ]


def test_no_earlier_list_counts_while_the_current_one_is_not_verified(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_CURRENT), pin_key=False)
    write_earlier(workspace, "1.9.1", {"papaia-data": "0.1.0"})
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert [m.name for m in view.modules] == ["papaia-me"]
    write_bom(workspace, _bom(_CURRENT), key=_OTHER_KEY)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.error == "signature"
    assert view.modules == ()


def test_the_earlier_lists_read_are_bounded(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_CURRENT))
    for patch in range(20):
        write_earlier(workspace, f"1.8.{patch}", {f"papaia-old{patch}": "0.1.0"})
    view = module_catalog.read_catalog(str(workspace), str(config))
    left_out = [m.name for m in view.modules if m.listed_in is not None]
    # Newest first: 1.8.19 down to 1.8.4.
    assert left_out == [f"papaia-old{patch}" for patch in range(19, 3, -1)]


# -- the address of a surface (Settings → Modules, /me) --------------------------------------

_ME_IN_THE_ENV = "https://me.core.example.org"


def _without_me(config: Path) -> None:
    """The catalog as a core writes it: Mein Bereich is a core profile and not in it."""
    path = config / "platform" / "services.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["services"] = [e for e in document["services"] if e["provider"] != "core:me"]
    path.write_text(json.dumps(document), encoding="utf-8")


def test_the_address_of_my_area_is_the_catalogs_when_it_lists_me(
    dirs: tuple[Path, Path],
) -> None:
    _, config = dirs
    write_catalog(config, {})
    _core_env(config, "me", ME_PUBLIC_URL=_ME_IN_THE_ENV)
    catalog = module_catalog.platform_catalog(str(config))
    address = module_catalog.surface_address(catalog, "me", str(config))
    assert address == "https://me.example.org/"


def test_the_address_of_my_area_comes_from_the_core_profile_me_without_a_catalog_entry(
    dirs: tuple[Path, Path],
) -> None:
    _, config = dirs
    write_catalog(config, {})
    _without_me(config)
    _core_env(config, "keycloak,me,work", ME_PUBLIC_URL=_ME_IN_THE_ENV)
    catalog = module_catalog.platform_catalog(str(config))
    assert catalog is not None and catalog.surface("me") is None
    assert module_catalog.surface_address(catalog, "me", str(config)) == _ME_IN_THE_ENV
    # Without any catalog the profile is enough as well.
    assert module_catalog.surface_address(None, "me", str(config)) == _ME_IN_THE_ENV


def test_without_mein_bereich_there_is_no_address(dirs: tuple[Path, Path]) -> None:
    _, config = dirs
    assert module_catalog.surface_address(None, "me", str(config)) is None
    # The address in the `.env` counts only while the core runs the profile.
    _core_env(config, "keycloak,work", ME_PUBLIC_URL=_ME_IN_THE_ENV)
    assert module_catalog.surface_address(None, "me", str(config)) is None
    unusable = ("", "javascript:alert(1)", "https://user:secret@me.example.org", "me.example.org")
    for address in unusable:
        _core_env(config, "me", ME_PUBLIC_URL=address)
        assert module_catalog.surface_address(None, "me", str(config)) is None, address


def test_only_a_module_the_core_runs_as_a_profile_has_an_address_outside_the_catalog(
    dirs: tuple[Path, Path],
) -> None:
    _, config = dirs
    _core_env(
        config,
        "me,work,flow",
        ME_PUBLIC_URL=_ME_IN_THE_ENV,
        WORK_PUBLIC_URL=_WORK_IN_THE_ENV,
        FLOW_PUBLIC_URL=_ME_IN_THE_ENV,
    )
    assert module_catalog.surface_address(None, "work", str(config)) == _WORK_IN_THE_ENV
    assert module_catalog.surface_address(None, "flow", str(config)) is None


def test_a_module_of_the_suite_is_installable_from_a_verified_list(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_ME))
    write_catalog(config, {"papaia-data": "running"})
    found = _by_name(module_catalog.read_catalog(str(workspace), str(config)))
    assert {n: m.installable for n, m in found.items()} == {
        "papaia-me": False,
        "papaia-studio": True,
        "papaia-data": False,
        "papaia-flow": True,
        "papaia-assist": True,
    }


def test_nothing_is_installable_from_a_list_that_is_not_verified(dirs: tuple[Path, Path]) -> None:
    workspace, config = dirs
    write_bom(workspace, pin_key=False)
    view = module_catalog.read_catalog(str(workspace), str(config))
    assert view.bom.verified is False
    assert not any(m.installable for m in view.modules)


def test_a_module_without_a_pinned_source_is_listed_but_not_installable(
    dirs: tuple[Path, Path],
) -> None:
    workspace, config = dirs
    bom = _bom()
    for repo in bom["repos"]:
        if repo["name"] == "papaia-flow":
            repo["commit"] = "abc"
            del repo["tag"]
    write_bom(workspace, bom)
    found = _by_name(module_catalog.read_catalog(str(workspace), str(config)))
    assert found["papaia-flow"].state == "available"
    assert found["papaia-flow"].installable is False
    assert found["papaia-data"].installable is True


# -- staging a module from the page ----------------------------------------------------------


@pytest.fixture
def staged(
    monkeypatch: pytest.MonkeyPatch, dirs: tuple[Path, Path]
) -> list[module_catalog.BomModule]:
    """Stands in for the clone: records what was asked and publishes a bare add-on directory."""
    from app.routers import api_modules  # noqa: PLC0415

    asked: list[module_catalog.BomModule] = []

    async def fake(
        *, workspace_dir: str, module: module_catalog.BomModule, url_template: str
    ) -> Path:
        asked.append(module)
        dest = Path(workspace_dir) / "addons" / "_suite" / module.name
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "papaia-app.yaml").write_text(f"name: {module.name}\n", encoding="utf-8")
        return dest

    monkeypatch.setattr(api_modules, "stage_module", fake)
    return asked


def _post(client: TestClient, name: str, *, csrf: str | None = _CSRF) -> Any:
    headers = {"Accept-Language": "en"}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    return client.post(f"/api/v1/modules/{name}/stage", headers=headers)


def test_staging_takes_the_module_at_the_pinned_source_and_names_where_to_go_on(
    client: TestClient, dirs: tuple[Path, Path], staged: list[module_catalog.BomModule]
) -> None:
    workspace, config = dirs
    write_bom(workspace)
    response = _post(_as(client, "admin"), "papaia-flow")
    assert response.status_code == 200
    assert response.json() == {
        "catalog": "suite",
        "url": "/addons/papaia-flow?catalog=suite&install=1",
    }
    assert [(m.name, m.tag, m.commit) for m in staged] == [("papaia-flow", "v0.1.0", "0" * 40)]
    registry = yaml.safe_load((config / "manager" / "catalogs.yaml").read_text(encoding="utf-8"))
    suite = next(c for c in registry["catalogs"] if c["name"] == "suite")
    assert suite["type"] == "local"
    assert suite["path"] == str(workspace / "addons" / "_suite")
    assert suite["enabled"] is True
    assert "module.stage" in (config / "manager" / "audit.log").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "profiles", "status", "fragment"),
    [
        ("papaia-nothing", "keycloak", 404, "not part of the suite"),
        ("papaia-me", "keycloak,me", 409, "part of the core"),
        ("papaia-work", "keycloak,me,work", 409, "part of the core"),
        ("papaia-data", "keycloak", 409, "already installed"),
    ],
)
def test_staging_refuses_what_cannot_be_installed_from_here(
    client: TestClient,
    dirs: tuple[Path, Path],
    staged: list[module_catalog.BomModule],
    name: str,
    profiles: str,
    status: int,
    fragment: str,
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom({**_WITH_ME, "papaia-work": "0.2.0"}))
    write_catalog(config, {"papaia-data": "running"})
    _core_env(config, profiles)
    response = _post(_as(client, "admin"), name)
    assert response.status_code == status
    assert fragment in response.json()["detail"]
    assert staged == []


def test_staging_refuses_a_module_the_suite_leaves_out(
    client: TestClient, dirs: tuple[Path, Path], staged: list[module_catalog.BomModule]
) -> None:
    workspace, _config = dirs
    write_bom(workspace, _bom(_CURRENT))
    write_earlier(workspace, "1.9.1", {"papaia-flow": "0.1.0"})
    response = _post(_as(client, "admin"), "papaia-flow")
    assert response.status_code == 409
    assert "not part of this suite" in response.json()["detail"]
    assert staged == []


def test_staging_refuses_a_list_that_is_not_verified(
    client: TestClient, dirs: tuple[Path, Path], staged: list[module_catalog.BomModule]
) -> None:
    write_bom(dirs[0], pin_key=False)
    response = _post(_as(client, "admin"), "papaia-flow")
    assert response.status_code == 409
    assert "not verified" in response.json()["detail"]
    assert staged == []


def test_staging_needs_an_administrator_and_the_csrf_token(
    client: TestClient, dirs: tuple[Path, Path], staged: list[module_catalog.BomModule]
) -> None:
    write_bom(dirs[0])
    assert _post(_as(client, "user"), "papaia-flow").status_code == 403
    assert _post(_as(client, "admin"), "papaia-flow", csrf=None).status_code == 403
    assert _post(_as(client, "admin"), "papaia-flow", csrf="wrong").status_code == 403
    assert staged == []


def test_staging_says_when_the_repository_cannot_be_read(
    client: TestClient, dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import module_source  # noqa: PLC0415
    from app.routers import api_modules  # noqa: PLC0415

    write_bom(dirs[0])

    async def unreachable(**_kw: Any) -> Path:
        raise module_source.ModuleFetchError("nobody home")

    monkeypatch.setattr(api_modules, "stage_module", unreachable)
    response = _post(_as(client, "admin"), "papaia-flow")
    assert response.status_code == 502
    assert response.json()["detail"] == "nobody home"


def test_the_page_offers_install_only_for_a_module_that_can_be_installed(
    client: TestClient, dirs: tuple[Path, Path]
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_ME))
    write_catalog(config, {"papaia-data": "running"})
    _core_env(config, "keycloak,me", ME_PUBLIC_URL="https://me.env.example.org")
    text = _as(client, "admin").get("/modules", headers={"Accept-Language": "en"}).text
    for name in ("papaia-studio", "papaia-flow", "papaia-assist"):
        assert f'data-install="{name}"' in text
    for name in ("papaia-me", "papaia-data"):
        assert f'data-install="{name}"' not in text
    assert "Part of the core: always on" in text
    # The catalog lists Mein Bereich (provider `core:me`), so its address is the catalog's,
    # as for every other module, and not the one of the `.env`.
    assert 'href="https://me.example.org/"' in text
    # The button needs the page's script.
    assert "/static/js/pages/modules.js" in text
    german = _as(client, "admin").get("/modules", headers={"Accept-Language": "de"}).text
    assert "Teil des Cores: immer an" in german
    assert "Mein Bereich" in german


def test_the_page_shows_the_running_workplace_as_part_of_the_core(
    client: TestClient, dirs: tuple[Path, Path]
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_WITH_WORK))
    write_catalog(config, {})
    _add_core_entry(config, "work", "running", admin_url="/admin/integrations")
    _core_env(config, "keycloak,me,work", WORK_PUBLIC_URL=_WORK_IN_THE_ENV)
    text = _as(client, "admin").get("/modules", headers={"Accept-Language": "de"}).text
    row = text[text.index('data-module="papaia-work"'):]
    row = row[: row.index("</tr>")]
    assert "Arbeitsplatz" in row
    assert "läuft" in row
    assert "Teil des Cores: immer an" in row
    assert 'href="https://work.example.org/"' in row
    assert 'href="https://work.example.org/admin/integrations"' in row
    assert "data-install=" not in row
    assert "verfügbar" not in row
    assert "papaia-ctl addon install" not in row


def test_the_page_lists_the_left_out_modules_with_the_suite_and_the_command(
    client: TestClient, dirs: tuple[Path, Path]
) -> None:
    workspace, config = dirs
    write_bom(workspace, _bom(_CURRENT))
    write_earlier(workspace, "1.9.1", {"papaia-flow": "0.1.0", "papaia-data": "0.1.0"})
    write_catalog(config, {"papaia-flow": "running"})
    text = _as(client, "admin").get("/modules", headers={"Accept-Language": "de"}).text

    def row(name: str) -> str:
        part = text[text.index(f'data-module="{name}"'):]
        return part[: part.index("</tr>")]

    data = row("papaia-data")
    assert "nicht in dieser Suite" in data
    assert "Nicht Teil von Suite 1.10.0; zuletzt in Suite 1.9.1 aufgeführt." in data
    assert "papaia-ctl addon install papaia-data --path=PATH --accept-unlisted-images" in data
    assert "data-install=" not in data
    flow = row("papaia-flow")
    assert "läuft" in flow
    assert "Nicht Teil von Suite 1.10.0; zuletzt in Suite 1.9.1 aufgeführt." in flow
    assert 'href="https://flow.example.org/"' in flow
    assert "accept-unlisted-images" not in flow
    assert "data-install=" not in text
    english = _as(client, "admin").get("/modules", headers={"Accept-Language": "en"}).text
    assert "not part of this suite" in english
    assert "Not part of suite 1.10.0; last listed in suite 1.9.1." in english


def test_the_page_names_the_command_when_the_list_is_not_verified(
    client: TestClient, dirs: tuple[Path, Path]
) -> None:
    write_bom(dirs[0], pin_key=False)
    text = _as(client, "admin").get("/modules", headers={"Accept-Language": "en"}).text
    assert "data-install=" not in text
    assert "papaia-ctl addon install papaia-flow --path=PATH" in text
    # Nothing on the page needs the script: it is not loaded.
    assert "/static/js/pages/modules.js" not in text

"""The optional modules: how the state is read, the `setup` options a switch becomes, and what a
request may ask for.

The core stores the choice (`COMPOSE_PROFILES`, `LOCALAI_IMAGE_VARIANT`); these tests pin that the
manager reads that, builds nothing but the options of one module, and refuses the rest before a job
is queued. The job itself is `test_config_service.py`, the HTTP surface `test_api_config.py`.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.core import ctl
from app.core.config import modules
from app.core.ctl import LOCALAI_VARIANTS, VOICE_VARIANTS, ModuleSetup, module_setup_flags
from app.core.rag import docling_configured


def _env(config_dir: Path, text: str) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / ".env").write_text(text, encoding="utf-8")


# -- the options a switch becomes ------------------------------------------------------


@pytest.mark.parametrize("variant", LOCALAI_VARIANTS)
def test_localai_on_names_the_variant(variant: str) -> None:
    assert module_setup_flags(ModuleSetup("localai", True, variant)) == [
        "--enable-local-ai=true",
        f"--localai-variant={variant}",
    ]


def test_localai_off_takes_no_variant() -> None:
    assert module_setup_flags(ModuleSetup("localai", False)) == ["--enable-local-ai=false"]
    with pytest.raises(ValueError, match="no variant"):
        module_setup_flags(ModuleSetup("localai", False, "cpu"))


@pytest.mark.parametrize("variant", [None, "", "vulkan", "auto", "cpu; rm -rf /", "--force"])
def test_localai_on_refuses_a_variant_it_does_not_offer(variant: str | None) -> None:
    with pytest.raises(ValueError, match="variant"):
        module_setup_flags(ModuleSetup("localai", True, variant))


def test_web_search_is_a_plain_switch() -> None:
    assert module_setup_flags(ModuleSetup("web-search", True)) == ["--enable-web-search=true"]
    assert module_setup_flags(ModuleSetup("web-search", False)) == ["--enable-web-search=false"]
    with pytest.raises(ValueError, match="no image variant"):
        module_setup_flags(ModuleSetup("web-search", True, "cpu"))


def test_the_rag_system_is_a_plain_switch() -> None:
    assert module_setup_flags(ModuleSetup("rag", True)) == ["--enable-rag=true"]
    assert module_setup_flags(ModuleSetup("rag", False)) == ["--enable-rag=false"]
    with pytest.raises(ValueError, match="no image variant"):
        module_setup_flags(ModuleSetup("rag", True, "cpu"))


@pytest.mark.parametrize("variant", VOICE_VARIANTS)
def test_voice_on_names_the_variant(variant: str) -> None:
    assert module_setup_flags(ModuleSetup("voice", True, variant)) == [
        "--enable-voice=true",
        f"--voice-variant={variant}",
    ]


def test_voice_off_takes_no_variant() -> None:
    assert module_setup_flags(ModuleSetup("voice", False)) == ["--enable-voice=false"]
    with pytest.raises(ValueError, match="no variant"):
        module_setup_flags(ModuleSetup("voice", False, "cpu"))


@pytest.mark.parametrize("variant", [None, "", "auto", "vulkan", "nvidia-cuda-12", "--force"])
def test_voice_on_refuses_a_variant_it_does_not_offer(variant: str | None) -> None:
    # `auto` probes the host, which the manager's container cannot see, and the LocalAI
    # catalogue's names are not the voice engine's.
    with pytest.raises(ValueError, match="variant"):
        module_setup_flags(ModuleSetup("voice", True, variant))


@pytest.mark.parametrize("name", ["manager", "mail", "me", "keycloak", "../x", ""])
def test_no_other_module_can_be_switched_with_a_module_setup(name: str) -> None:
    # The mail relay is switched with `SmtpSetup`, which also carries its server settings. My
    # area is a mandatory component of the core: `setup` refuses to switch it off.
    with pytest.raises(ValueError, match="cannot be switched"):
        module_setup_flags(ModuleSetup(name, True))


def test_setup_gets_nothing_but_the_options_of_the_module(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake(**kwargs: Any) -> tuple[int, str, str]:
        seen.update(kwargs)
        return 0, "", ""

    monkeypatch.setattr(ctl, "_run_py", fake)
    asyncio.run(
        ctl.run_module_setup(
            ModuleSetup("localai", True, "cpu"), workspace_dir="/w", config_dir="/c"
        )
    )
    assert seen["command"] == "setup"
    assert seen["extra_flags"] == ["--enable-local-ai=true", "--localai-variant=cpu"]
    for flag in seen["extra_flags"]:
        assert not flag.startswith(("--force", "--env", "--host", "--app-host"))


def test_the_read_only_commands_and_the_writers_stay_apart() -> None:
    assert {"render-preview", "module-info"} <= ctl.ALLOWED_PY_COMMANDS
    # The two writers of this page; the others belong to Settings -> Installation.
    assert {"setup", "module-purge"} <= ctl.ALLOWED_PY_WRITE_COMMANDS
    assert not ctl.ALLOWED_PY_COMMANDS & ctl.ALLOWED_PY_WRITE_COMMANDS


# -- the state ----------------------------------------------------------------------------


def test_the_state_comes_from_compose_profiles(tmp_path: Path) -> None:
    _env(tmp_path, "COMPOSE_PROFILES=nginx,librechat,librechat-websearch,smtp\n")
    on = {row["name"]: row["enabled"] for row in modules.state(str(tmp_path), str(tmp_path / "w"))}
    assert on == {
        "librechat": True,
        "localai": False,
        "web-search": True,
        "rag": False,
        "rag-docling": False,
        "voice": False,
        "mail": True,
        "knowledge-map": False,
        "memory": False,
        "me": False,
        "work": False,
        "connect": False,
        "manager": False,
    }


def test_the_knowledge_map_is_a_plain_switch() -> None:
    assert module_setup_flags(ModuleSetup("knowledge-map", True)) == [
        "--enable-knowledge-map=true"
    ]
    assert module_setup_flags(ModuleSetup("knowledge-map", False)) == [
        "--enable-knowledge-map=false"
    ]
    with pytest.raises(ValueError, match="no image variant"):
        module_setup_flags(ModuleSetup("knowledge-map", True, "cpu"))


def test_the_eleven_optional_modules_are_switchable_and_the_mandatory_ones_are_not() -> None:
    assert set(modules.SWITCHABLE) == {
        "librechat", "localai", "web-search", "rag", "voice", "mail", "knowledge-map", "memory",
        "connect", "litellm", "rag-docling",
    }
    assert set(modules.SWITCHABLE) == set(ctl.PURGE_MODULES) | {"rag-docling"}
    rows = modules.state("/nonexistent", "/nonexistent")
    by_name = {r["name"]: r for r in rows}
    for name in ("me", "work", "manager"):
        assert by_name[name]["switchable"] is False, name
        assert by_name[name]["note"], name
    assert by_name["me"]["mandatory"] is True
    assert by_name["work"]["mandatory"] is True
    assert by_name["manager"]["mandatory"] is False
    assert "me" not in ctl.MODULE_SETUP_FLAGS
    assert "work" not in ctl.MODULE_SETUP_FLAGS


def test_the_variant_defaults_to_cpu_and_is_read_back(tmp_path: Path) -> None:
    _env(tmp_path, "COMPOSE_PROFILES=localai\n")
    assert modules.stored_variant(str(tmp_path)) == "cpu"
    _env(tmp_path, "COMPOSE_PROFILES=localai\nLOCALAI_IMAGE_VARIANT=nvidia-cuda-12\n")
    assert modules.stored_variant(str(tmp_path)) == "nvidia-cuda-12"


def test_the_voice_variant_defaults_to_cpu_and_is_read_back(tmp_path: Path) -> None:
    _env(tmp_path, "COMPOSE_PROFILES=voice\n")
    assert modules.stored_variant(str(tmp_path), "voice") == "cpu"
    _env(tmp_path, "COMPOSE_PROFILES=voice\nVOICE_TTS_IMAGE_VARIANT=hipblas\n")
    assert modules.stored_variant(str(tmp_path), "voice") == "hipblas"


def test_the_revision_changes_with_the_profiles_and_the_variant(tmp_path: Path) -> None:
    _env(tmp_path, "COMPOSE_PROFILES=nginx\n")
    first = modules.revision(str(tmp_path))
    _env(tmp_path, "COMPOSE_PROFILES=nginx,localai\n")
    second = modules.revision(str(tmp_path))
    _env(tmp_path, "COMPOSE_PROFILES=nginx,localai\nLOCALAI_IMAGE_VARIANT=intel\n")
    third = modules.revision(str(tmp_path))
    fourth_env = "COMPOSE_PROFILES=nginx,localai\nLOCALAI_IMAGE_VARIANT=intel\n"
    _env(tmp_path, fourth_env + "VOICE_TTS_IMAGE_VARIANT=nvidia\n")
    fourth = modules.revision(str(tmp_path))
    assert len({first, second, third, fourth}) == 4


def test_the_revision_ignores_the_order_of_the_profiles(tmp_path: Path) -> None:
    _env(tmp_path, "COMPOSE_PROFILES=a,b\n")
    one = modules.revision(str(tmp_path))
    _env(tmp_path, "COMPOSE_PROFILES=b,a\n")
    assert modules.revision(str(tmp_path)) == one


def test_the_service_count_is_read_from_the_compose_fragments(tmp_path: Path) -> None:
    src = tmp_path / "papaia" / "src"
    (src / "ai").mkdir(parents=True)
    (src / "docker-compose.yml").write_text(
        "include:\n  - ai/docker-compose.yml\n", encoding="utf-8"
    )
    (src / "ai" / "docker-compose.yml").write_text(
        "services:\n"
        "  a:\n    profiles: [localai]\n    labels:\n      de.fidonis.module: papaia-localai\n"
        "  b:\n    profiles: [localai]\n    labels:\n      de.fidonis.module: papaia-localai\n"
        "  c:\n    profiles: [other]\n",
        encoding="utf-8",
    )
    assert modules.service_count(str(tmp_path), "localai") == (2, 1)
    assert modules.service_count(str(tmp_path), "nothing") == (0, 0)


# -- what a request may ask ---------------------------------------------------------------


def test_enabling_localai_needs_a_variant_the_page_offers() -> None:
    assert modules.validate_enable("localai", "intel") == "intel"
    with pytest.raises(modules.ModuleError, match="Choose"):
        modules.validate_enable("localai", None)
    with pytest.raises(modules.ModuleError, match="set on the host"):
        modules.validate_enable("localai", "vulkan")
    with pytest.raises(modules.ModuleError, match="Unknown"):
        modules.validate_enable("localai", "quantum")


def test_enabling_voice_needs_a_variant_the_page_offers() -> None:
    assert modules.validate_enable("voice", "hipblas") == "hipblas"
    with pytest.raises(modules.ModuleError, match="Choose"):
        modules.validate_enable("voice", None)
    # `auto` is host-only (the probe looks at the host), and LocalAI's names are not the
    # voice engine's.
    for variant in ("auto", "nvidia-cuda-12", "vulkan"):
        with pytest.raises(modules.ModuleError, match="Unknown"):
            modules.validate_enable("voice", variant)


def test_enabling_anything_else_takes_no_variant() -> None:
    for name in ("web-search", "rag", "mail"):
        assert modules.validate_enable(name, None) is None
        with pytest.raises(modules.ModuleError, match="no accelerator variant"):
            modules.validate_enable(name, "cpu")
    for name in ("manager", "nope"):
        with pytest.raises(modules.ModuleError, match="can't be switched"):
            modules.validate_enable(name, None)


# -- a core that ships (or lacks) the module operations -----------------------------------


def _core(
    workspace: Path,
    *,
    operations: bool = True,
    profiles: tuple[str, ...] = (),
    listed: tuple[str, ...] = (),
) -> None:
    """A workspace whose `papaia/` has Compose fragments for `profiles` (one service each) and,
    with `operations`, the core's `tools/lib/modules.py`, whose module table names `listed`."""
    src = workspace / "papaia" / "src"
    src.mkdir(parents=True)
    (src / "docker-compose.yml").write_text(
        "include:\n  - m/docker-compose.yml\n", encoding="utf-8"
    )
    (src / "m").mkdir()
    services = "".join(
        f"  svc-{p}:\n    profiles: [{p}]\n    labels:\n      de.fidonis.module: papaia-{p}\n"
        for p in profiles
    )
    (src / "m" / "docker-compose.yml").write_text(f"services:\n{services}", encoding="utf-8")
    if operations:
        lib = workspace / "papaia" / "tools" / "lib"
        lib.mkdir(parents=True)
        (lib / "modules.py").write_text(
            "MODULES = {\n"
            + "".join(f'    "{name}": ModuleSpec(name="{name}"),\n' for name in listed)
            + "}\n",
            encoding="utf-8",
        )


def test_the_core_manages_modules_when_it_ships_the_module_operations(tmp_path: Path) -> None:
    _core(tmp_path / "new")
    _core(tmp_path / "old", operations=False)
    assert modules.core_manages_modules(str(tmp_path / "new")) is True
    assert modules.core_manages_modules(str(tmp_path / "old")) is False


def test_rag_voice_mail_and_the_map_need_a_core_with_the_module_operations(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(
        tmp_path / "w",
        operations=False,
        profiles=("rag", "voice", "smtp", "localai", "knowledge-map"),
    )
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["localai"]["switchable"] is True
    for name in ("rag", "voice", "mail", "knowledge-map"):
        assert rows[name]["switchable"] is False
        assert "too old" in str(rows[name]["problem"])
        assert rows[name]["can_delete"] is False


def test_a_profile_the_core_does_not_have_cannot_be_switched(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", profiles=("localai",))
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["localai"]["switchable"] is True
    assert rows["rag"]["switchable"] is False
    assert "too old" in str(rows["rag"]["problem"])


def test_a_module_that_is_on_can_always_be_switched_off(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,rag\n")
    _core(tmp_path / "w", operations=False, profiles=("rag",))
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["rag"]["switchable"] is True
    assert rows["rag"]["can_delete"] is False


def test_a_distributed_installation_offers_to_keep_everything_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,rag\n")
    _core(tmp_path / "w", profiles=("rag", "smtp", "localai"))
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["rag"]["keep_only"] == ""
    monkeypatch.setattr(modules.nodes, "is_distributed", lambda config_dir: True)
    monkeypatch.setattr(modules.nodes, "_placement", lambda config_dir: None)
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    for name in ("rag", "mail", "localai"):
        assert "distributed installation" in str(rows[name]["keep_only"])
    assert rows["rag"]["can_delete"] is True


def test_the_rag_link_is_offered_only_while_the_rag_system_is_on(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("rag", "smtp"))
    _env(config, "COMPOSE_PROFILES=nginx\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["rag"]["link"] == ""
    assert rows["mail"]["link"] == "/mail/server"
    _env(config, "COMPOSE_PROFILES=nginx,rag\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["rag"]["link"] == "/connections"


@pytest.mark.parametrize(
    ("name", "flag"), [("librechat", "--enable-librechat"), ("connect", "--enable-connect")]
)
def test_the_chat_and_the_connection_registry_are_plain_switches(name: str, flag: str) -> None:
    assert module_setup_flags(ModuleSetup(name, True)) == [f"{flag}=true"]
    assert module_setup_flags(ModuleSetup(name, False)) == [f"{flag}=false"]
    with pytest.raises(ValueError, match="no image variant"):
        module_setup_flags(ModuleSetup(name, True, "cpu"))


def test_switching_the_registry_recreates_my_area_and_needs_the_module_operations() -> None:
    assert modules.SWITCHABLE["connect"].recreate == ("me",)
    assert modules.SWITCHABLE["connect"].needs_core_modules is True
    assert modules.SWITCHABLE["connect"].link == ""
    assert modules.SWITCHABLE["connect"].link_surface == ""
    [me] = [m for m in modules.MODULES if m.name == "me"]
    assert (me.switchable, me.mandatory, me.link_surface) == (False, True, "me")


class _Surface:
    public_url = "https://papaia.example.test/me/"


class _Catalog:
    def __init__(self, surfaces: dict[str, _Surface]) -> None:
        self._surfaces = surfaces

    def surface(self, surface_id: str) -> _Surface | None:
        return self._surfaces.get(surface_id)


def test_my_area_links_to_the_catalogs_address_only_while_it_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("me", "connect"))
    with_me = _Catalog({"me": _Surface()})
    monkeypatch.setattr(modules, "platform_catalog", lambda config_dir: with_me)
    _env(config, "COMPOSE_PROFILES=nginx\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["me"]["link"] == ""
    assert rows["me"]["switchable"] is False
    _env(config, "COMPOSE_PROFILES=nginx,me,connect\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["me"]["link"] == "https://papaia.example.test/me/"
    assert rows["connect"]["link"] == ""
    monkeypatch.setattr(modules, "platform_catalog", lambda config_dir: _Catalog({}))
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["me"]["link"] == ""
    monkeypatch.setattr(modules, "platform_catalog", lambda config_dir: None)
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["me"]["link"] == ""


def test_my_area_links_to_the_cores_address_when_the_catalog_does_not_list_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real core keeps Mein Bereich out of the catalog and names its address in its `.env`."""
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("me", "connect"))
    address = "ME_PUBLIC_URL=https://me.papaia.example.test/\n"
    for catalog in (_Catalog({}), None):
        monkeypatch.setattr(modules, "platform_catalog", lambda config_dir, c=catalog: c)
        _env(config, "COMPOSE_PROFILES=nginx,me\n" + address)
        rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
        assert rows["me"]["link"] == "https://me.papaia.example.test/"
        _env(config, "COMPOSE_PROFILES=nginx\n" + address)
        rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
        assert rows["me"]["link"] == ""


def test_the_workplace_links_to_the_cores_address_when_the_catalog_does_not_list_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Like Mein Bereich, the workplace is a core profile: without a surface `work` in the
    catalog its row links to `WORK_PUBLIC_URL` of the core's `.env` while the profile is on."""
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("me", "work"))
    address = "WORK_PUBLIC_URL=https://work.papaia.example.test/\n"
    for catalog in (_Catalog({}), None):
        monkeypatch.setattr(modules, "platform_catalog", lambda config_dir, c=catalog: c)
        _env(config, "COMPOSE_PROFILES=nginx,me,work\n" + address)
        rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
        assert rows["work"]["link"] == "https://work.papaia.example.test/"
        _env(config, "COMPOSE_PROFILES=nginx,me\n" + address)
        rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
        assert rows["work"]["link"] == ""


def test_the_workplace_links_to_the_catalogs_address_only_while_it_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("me", "work"))
    workplace = _Surface()
    workplace.public_url = "https://work.papaia.example.test/"
    with_work = _Catalog({"work": workplace})
    monkeypatch.setattr(modules, "platform_catalog", lambda config_dir: with_work)
    [work] = [m for m in modules.MODULES if m.name == "work"]
    assert (work.switchable, work.mandatory, work.link_surface) == (False, True, "work")
    _env(config, "COMPOSE_PROFILES=nginx,me\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["work"]["link"] == ""
    _env(config, "COMPOSE_PROFILES=nginx,me,work\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["work"]["link"] == "https://work.papaia.example.test/"
    assert rows["me"]["link"] == ""


def test_the_ai_map_link_is_offered_only_while_the_map_is_on(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("knowledge-map",))
    _env(config, "COMPOSE_PROFILES=nginx\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["knowledge-map"]["link"] == ""
    assert rows["knowledge-map"]["switchable"] is True
    _env(config, "COMPOSE_PROFILES=nginx,knowledge-map\n")
    rows = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "w"))}
    assert rows["knowledge-map"]["link"] == "/knowledge-map"


def test_only_the_map_names_its_operator_files_as_the_ai_map_page_does(tmp_path: Path) -> None:
    rows = {r["name"]: r for r in modules.state(str(tmp_path), str(tmp_path / "w"))}
    labels = rows["knowledge-map"]["operator_files"]
    assert isinstance(labels, dict)
    # The paths the core's `module-info` names them by.
    assert set(labels) == {
        "overlay/knowledge-map/sources.yaml",
        "overlay/knowledge-map/overrides.yaml",
        "overlay/knowledge-map/goldset.yaml",
        "overlay/knowledge-map/governance.yaml",
    }
    assert labels["overlay/knowledge-map/goldset.yaml"]["label"] == "Gold set"
    for name, row in rows.items():
        if name != "knowledge-map":
            assert row["operator_files"] is None, name


# -- what the core would refuse, asked first ----------------------------------------------


def _deployment(config: Path, *entries: tuple[str, bool]) -> None:
    config.mkdir(parents=True, exist_ok=True)
    body = "".join(f"  - name: {n}\n    active: {str(a).lower()}\n" for n, a in entries)
    (config / "deployment.yaml").write_text(f"addons:\n{body}", encoding="utf-8")


def test_an_active_addon_with_the_same_services_blocks_the_rag_system(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", profiles=("rag",))
    _deployment(config, ("qdrant-ingest", True), ("qdrant", False), ("other", True))
    assert modules.conflicting_addons(str(config)) == ["qdrant-ingest"]
    with pytest.raises(modules.ModuleError, match="qdrant-ingest"):
        modules.check_enable("rag", str(config), str(tmp_path / "w"))


def test_an_inactive_addon_does_not_block_the_rag_system(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", profiles=("rag",))
    _deployment(config, ("qdrant", False))
    modules.check_enable("rag", str(config), str(tmp_path / "w"))


def test_the_mail_relay_needs_a_mail_server_to_switch_on(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", profiles=("smtp",))
    with pytest.raises(modules.ModuleError, match="No mail server"):
        modules.check_enable("mail", str(config), str(tmp_path / "w"))
    module_env = config / "infra" / "smtp-relay" / ".env"
    module_env.parent.mkdir(parents=True)
    module_env.write_text(
        "SMTP_RELAY_UPSTREAM_HOST=smtp.example.org\nSMTP_RELAY_FROM_ADDRESS=a@example.org\n",
        encoding="utf-8",
    )
    modules.check_enable("mail", str(config), str(tmp_path / "w"))


def test_enabling_on_a_core_without_the_module_operations_is_refused(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", operations=False, profiles=("rag",))
    with pytest.raises(modules.ModuleError, match="too old"):
        modules.check_enable("rag", str(config), str(tmp_path / "w"))


def test_a_module_the_core_has_no_services_for_is_refused(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", profiles=("localai",))
    with pytest.raises(modules.ModuleError, match="has no Web Search"):
        modules.check_enable("web-search", str(config), str(tmp_path / "w"))


# -- what a switch-off may delete ---------------------------------------------------------


def test_keeping_everything_needs_no_confirmation(tmp_path: Path) -> None:
    assert modules.validate_scope(
        "rag", "keep", None, str(tmp_path), config_dir=str(tmp_path)
    ) == "keep"


@pytest.mark.parametrize("scope", ["data", "all"])
def test_a_deletion_needs_the_modules_name_typed_back(tmp_path: Path, scope: str) -> None:
    _core(tmp_path / "w")
    assert modules.validate_scope(
        "rag", scope, " rag ", str(tmp_path / "w"), config_dir=str(tmp_path)
    ) == scope
    for wrong in (None, "", "RAG", "mail", "rag data"):
        with pytest.raises(modules.ModuleError, match="Type the module name"):
            modules.validate_scope(
                "rag", scope, wrong, str(tmp_path / "w"), config_dir=str(tmp_path)
            )


def test_no_fourth_state_exists(tmp_path: Path) -> None:
    # Settings alone are not offered: they can't be deleted with the data kept.
    assert modules.SCOPES == ("keep", "data", "all")
    for scope in ("config", "settings", "", "ALL", "data,config"):
        with pytest.raises(modules.ModuleError, match="Choose"):
            modules.validate_scope(
                "rag", scope, "rag", str(tmp_path), config_dir=str(tmp_path)
            )


def test_a_core_that_cannot_delete_refuses_a_deletion(tmp_path: Path) -> None:
    _core(tmp_path / "w", operations=False)
    with pytest.raises(modules.ModuleError, match="can't delete"):
        modules.validate_scope(
            "rag", "data", "rag", str(tmp_path / "w"), config_dir=str(tmp_path)
        )
    assert modules.validate_scope(
        "rag", "keep", None, str(tmp_path / "w"), config_dir=str(tmp_path)
    ) == "keep"


def test_a_distributed_installation_refuses_a_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The core refuses `stop --volumes` across nodes, and `module-purge` only sees the
    # controller's volumes.
    _core(tmp_path / "w")
    monkeypatch.setattr(modules.nodes, "is_distributed", lambda config_dir: True)
    for scope in ("data", "all"):
        with pytest.raises(modules.ModuleError, match="distributed installation"):
            modules.validate_scope(
                "rag", scope, "rag", str(tmp_path / "w"), config_dir=str(tmp_path)
            )
    assert modules.validate_scope(
        "rag", "keep", None, str(tmp_path / "w"), config_dir=str(tmp_path)
    ) == "keep"


def test_operator_files_stay_unless_asked_for(tmp_path: Path) -> None:
    # Not asked for: nothing to check, whatever the module or the confirmation.
    for name in ("knowledge-map", "rag"):
        assert modules.validate_operator_files(
            name, False, None, str(tmp_path), config_dir=str(tmp_path)
        ) is False


def test_operator_files_need_the_name_typed_back(tmp_path: Path) -> None:
    _core(tmp_path / "w")
    assert modules.validate_operator_files(
        "knowledge-map", True, " knowledge-map ", str(tmp_path / "w"), config_dir=str(tmp_path)
    ) is True
    for wrong in (None, "", "knowledge map", "rag"):
        with pytest.raises(modules.ModuleError, match="Type the module name"):
            modules.validate_operator_files(
                "knowledge-map", True, wrong, str(tmp_path / "w"), config_dir=str(tmp_path)
            )


@pytest.mark.parametrize("name", ["rag", "voice", "mail", "localai", "web-search", "manager"])
def test_only_the_map_has_operator_files_to_delete(tmp_path: Path, name: str) -> None:
    _core(tmp_path / "w")
    with pytest.raises(modules.ModuleError, match="no files of its own"):
        modules.validate_operator_files(
            name, True, name, str(tmp_path / "w"), config_dir=str(tmp_path)
        )


def test_operator_files_need_a_core_that_can_delete_and_a_single_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _core(tmp_path / "old", operations=False)
    with pytest.raises(modules.ModuleError, match="can't delete"):
        modules.validate_operator_files(
            "knowledge-map", True, "knowledge-map", str(tmp_path / "old"), config_dir=str(tmp_path)
        )
    _core(tmp_path / "w")
    monkeypatch.setattr(modules.nodes, "is_distributed", lambda config_dir: True)
    with pytest.raises(modules.ModuleError, match="distributed installation"):
        modules.validate_operator_files(
            "knowledge-map", True, "knowledge-map", str(tmp_path / "w"), config_dir=str(tmp_path)
        )


# -- what the core reports about a module -------------------------------------------------


def _answer(monkeypatch: pytest.MonkeyPatch, code: int, out: str, err: str = "") -> list[str]:
    asked: list[str] = []

    async def fake(name: str, **kwargs: Any) -> tuple[int, str, str]:
        asked.append(name)
        return code, out, err

    monkeypatch.setattr(modules, "run_module_info", fake)
    return asked


async def test_the_info_is_the_cores_document_marked_available(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _core(tmp_path / "w")
    document = '{"module": "rag", "volumes": [{"key": "q", "name": "p_q", "exists": true}]}'
    asked = _answer(monkeypatch, 0, document)
    info = await modules.module_info("rag", workspace_dir=str(tmp_path / "w"), config_dir="/c")
    assert asked == ["rag"]
    assert info["available"] is True
    assert info["volumes"][0]["name"] == "p_q"


async def test_the_directories_of_a_later_core_are_passed_through(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # papAIa 1.9.0 adds `directories`: empty for every module but a native LocalAI, which lists
    # its folders on the Mac there and has no volumes. The document is handed on as it is.
    _core(tmp_path / "w")
    document = (
        '{"module": "localai", "volumes": [], "directories": [{"path": '
        '"/Users/operator/workspace/localai/papaia/models", "exists": true}], '
        '"settings": {"dirs": ["ai/localai"]}}'
    )
    _answer(monkeypatch, 0, document)
    info = await modules.module_info("localai", workspace_dir=str(tmp_path / "w"), config_dir="/c")
    assert info["available"] is True
    assert info["volumes"] == []
    assert info["directories"][0]["path"].endswith("/models")


@pytest.mark.parametrize(
    ("code", "out", "err", "reason"),
    [
        (2, "", "ERROR: unknown module", "unknown module"),
        (0, "not json", "", "could not be read"),
        (0, "[1, 2]", "", "could not be read"),
    ],
)
async def test_an_answer_that_is_not_usable_leaves_the_plain_switch_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int, out: str, err: str, reason: str
) -> None:
    _core(tmp_path / "w")
    _answer(monkeypatch, code, out, err)
    info = await modules.module_info("rag", workspace_dir=str(tmp_path / "w"), config_dir="/c")
    assert info["available"] is False
    assert reason in info["reason"]


async def test_a_core_without_the_operations_is_not_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _core(tmp_path / "w", operations=False)
    asked = _answer(monkeypatch, 0, "{}")
    info = await modules.module_info("rag", workspace_dir=str(tmp_path / "w"), config_dir="/c")
    assert info["available"] is False
    assert asked == []


async def test_a_child_that_cannot_run_is_not_available(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _core(tmp_path / "w")

    async def broken(name: str, **kwargs: Any) -> tuple[int, str, str]:
        raise ctl.CtlError("timed out", exit_code=124)

    monkeypatch.setattr(modules, "run_module_info", broken)
    info = await modules.module_info("mail", workspace_dir=str(tmp_path / "w"), config_dir="/c")
    assert info["available"] is False
    assert "did not answer" in info["reason"]


async def test_an_unknown_module_is_refused_before_the_core_is_asked() -> None:
    with pytest.raises(modules.ModuleError, match="can't be switched"):
        await modules.module_info("manager", workspace_dir="/w", config_dir="/c")


# -- the answers to what `setup` asks -------------------------------------------------------


def test_an_empty_answer_is_no_answer() -> None:
    for value in (None, "", "   "):
        assert modules.validate_public_url("rag", value) is None


def test_a_url_is_checked_and_cleaned() -> None:
    assert modules.validate_public_url("rag", " https://q.example.org:6333/ ") == (
        "https://q.example.org:6333"
    )
    assert modules.validate_public_url("localai", "http://ai.lan:8080") == "http://ai.lan:8080"


def test_a_url_that_is_wrong_says_what_is_wrong() -> None:
    with pytest.raises(modules.ModuleError, match="public URL is not valid.*http://"):
        modules.validate_public_url("rag", "qdrant.example.org")


@pytest.mark.parametrize("name", ["web-search", "mail", "manager", "nope"])
def test_a_module_without_a_url_question_takes_none(name: str) -> None:
    with pytest.raises(modules.ModuleError, match="takes no public URL"):
        modules.validate_public_url(name, "https://x.example.org")


def test_the_relay_is_not_refused_for_lacking_a_server_when_the_request_brings_one(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "w", profiles=("smtp",))
    with pytest.raises(modules.ModuleError, match="No mail server"):
        modules.check_enable("mail", str(config), str(tmp_path / "w"))
    modules.check_enable("mail", str(config), str(tmp_path / "w"), mail_given=True)


def test_the_mail_dialog_starts_from_what_the_core_stored_and_never_has_the_password(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    module = config / "infra" / "smtp-relay"
    module.mkdir(parents=True)
    (module / ".env").write_text(
        "SMTP_RELAY_UPSTREAM_HOST=smtp.example.org\nSMTP_RELAY_UPSTREAM_USER=mailer\n",
        encoding="utf-8",
    )
    (module / "upstream-password").write_text("s3cret-value", encoding="utf-8")
    defaults = modules.mail_defaults(str(config), str(tmp_path / "w"))
    assert defaults["host"] == "smtp.example.org"
    assert defaults["user"] == "mailer" and defaults["has_password"] is True
    assert defaults["security"] == "starttls" and defaults["port"] == 587
    assert "s3cret" not in str(defaults)
    assert set(defaults) == {
        "host",
        "port",
        "security",
        "user",
        "login",
        "has_password",
        "from_address",
        "from_name",
        "from_name_settable",
    }
    assert defaults["from_name_settable"] is False  # no core that keeps such a name
    # The name of the installation, here the one the core stored.
    assert defaults["from_name"] == "papAIa"


def test_a_module_that_was_never_set_up_starts_the_mail_dialog_empty(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    defaults = modules.mail_defaults(str(config), str(tmp_path / "w"))
    assert (defaults["host"], defaults["user"], defaults["has_password"]) == ("", "", False)
    assert defaults["security"] == "starttls"


async def test_the_open_questions_come_with_the_info(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _core(tmp_path / "w")
    document = (
        '{"module": "rag", "questions": [{"key": "QDRANT_PUBLIC_URL", "option": "--qdrant-host",'
        ' "label": "Public URL of Qdrant", "default": "https://h:6333", "value": "", "ask": true}]}'
    )
    _answer(monkeypatch, 0, document)
    info = await modules.module_info("rag", workspace_dir=str(tmp_path / "w"), config_dir="/c")
    assert info["questions"][0]["ask"] is True
    assert info["questions"][0]["default"] == "https://h:6333"


# -- the chat (core 1.11.0) ------------------------------------------------------------------


def test_the_chat_is_switched_only_by_a_core_that_lists_it_among_its_modules(
    tmp_path: Path,
) -> None:
    # Before 1.11.0 the chat was part of every installation: its profile was there, but
    # `setup` had no switch for it.
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,librechat\n")
    _core(tmp_path / "old", profiles=("librechat",))
    _core(tmp_path / "new", profiles=("librechat",), listed=("librechat", "me"))
    assert modules.core_lists_module(str(tmp_path / "old"), "librechat") is False
    assert modules.core_lists_module(str(tmp_path / "new"), "librechat") is True
    assert modules.core_lists_module(str(tmp_path / "nonexistent"), "librechat") is False
    old = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "old"))}
    new = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "new"))}
    assert old["librechat"]["supported"] is False
    assert "too old" in str(old["librechat"]["problem"])
    assert new["librechat"]["supported"] is True
    assert new["librechat"]["switchable"] is True
    _env(config, "COMPOSE_PROFILES=nginx\n")
    with pytest.raises(modules.ModuleError, match="1.11.0"):
        modules.check_enable("librechat", str(config), str(tmp_path / "old"))
    modules.check_enable("librechat", str(config), str(tmp_path / "new"))


def test_the_web_search_of_a_core_before_1_16_needs_the_chat(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=("librechat", "librechat-websearch"), listed=("librechat",))
    _env(config, "COMPOSE_PROFILES=nginx\n")
    with pytest.raises(modules.ModuleError, match="needs Chat \\(LibreChat\\)"):
        modules.check_enable("web-search", str(config), str(tmp_path / "w"))
    _env(config, "COMPOSE_PROFILES=nginx,librechat\n")
    modules.check_enable("web-search", str(config), str(tmp_path / "w"))


def test_switching_the_chat_off_takes_the_web_search_and_syncs_the_realm() -> None:
    chat = modules.SWITCHABLE["librechat"]
    assert chat.takes_along == ("librechat-websearch",)
    assert chat.sync_realm is True
    assert modules.SWITCHABLE["mail"].sync_realm is True
    assert {name for name, m in modules.SWITCHABLE.items() if m.sync_realm} == {
        "librechat", "mail", "memory"
    }


def test_the_chat_is_not_switched_off_through_a_core_without_its_switch(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,librechat\n")
    _core(tmp_path / "old", profiles=("librechat",))
    _core(tmp_path / "new", profiles=("librechat",), listed=("librechat",))
    old = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "old"))}
    assert old["librechat"]["switchable"] is False  # on, but the core can't switch it
    with pytest.raises(modules.ModuleError, match="1.11.0"):
        modules.validate_scope("librechat", "keep", None, str(tmp_path / "old"),
                               config_dir=str(config))
    assert modules.validate_scope(
        "librechat", "keep", None, str(tmp_path / "new"), config_dir=str(config)
    ) == "keep"


# -- the web search, as the installed core ships it ------------------------------------

_SEARCH = ("web-search", "web-search-mcp", "librechat-websearch", "librechat", "work")
_CHAT_SEARCH = ("librechat", "librechat-websearch")


def _search_row(config: Path, workspace: Path) -> dict[str, Any]:
    [row] = [
        r for r in modules.state(str(config), str(workspace)) if r["name"] == "web-search"
    ]
    return row


def test_the_web_search_no_longer_needs_the_chat(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,work\n")
    _core(tmp_path / "w", profiles=_SEARCH, listed=("librechat",))
    modules.check_enable("web-search", str(config), str(tmp_path / "w"))
    row = _search_row(config, tmp_path / "w")
    assert (row["profile"], row["switchable"], row["enabled"]) == ("web-search", True, False)
    assert "mcp-websearch" in str(row["note"])


def test_the_web_search_row_says_that_switching_it_interrupts_the_workplace(
    tmp_path: Path,
) -> None:
    """Only on a core where the switch recreates the workplace; before 1.16.0 it does not."""
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,work\n")
    _core(tmp_path / "new", profiles=_SEARCH, listed=("librechat",))
    _core(tmp_path / "old", profiles=_CHAT_SEARCH, listed=("librechat",))
    said = "recreates the workplace and its database container"
    assert said in str(_search_row(config, tmp_path / "new")["note"])
    assert said not in str(_search_row(config, tmp_path / "old")["note"])


def test_the_web_search_is_defined_by_the_core_that_is_installed(tmp_path: Path) -> None:
    listed = modules.SWITCHABLE["web-search"]
    _core(tmp_path / "new", profiles=_SEARCH)
    _core(tmp_path / "old", profiles=_CHAT_SEARCH)
    new = modules.installed(listed, str(tmp_path / "new"))
    assert new is listed
    assert new.parts == ("web-search-mcp", "librechat-websearch")
    assert new.needs_profile == ""
    assert new.recreate == ("work",)
    old = modules.installed(listed, str(tmp_path / "old"))
    assert old.profile == "librechat-websearch"
    assert old.needs_profile == "librechat"
    assert old.parts == old.recreate == ()
    assert old.note == ""
    # A workspace that cannot be read says nothing about the core.
    assert modules.installed(listed, str(tmp_path / "gone")) is listed
    assert modules.installed(modules.SWITCHABLE["rag"], str(tmp_path / "old")) is (
        modules.SWITCHABLE["rag"]
    )


@pytest.mark.parametrize(
    ("core", "name"),
    [
        (core, name)
        for core in (_SEARCH, _CHAT_SEARCH)
        for name in ("librechat-websearch", "searxng", "firecrawl", "jinaai")
    ]
    + [(_SEARCH, "web-search")],
)
def test_the_web_search_is_on_under_every_name_the_core_renames(
    tmp_path: Path, core: tuple[str, ...], name: str
) -> None:
    config = tmp_path / "config"
    _env(config, f"COMPOSE_PROFILES=nginx,librechat,{name}\n")
    _core(tmp_path / "w", profiles=core)
    assert _search_row(config, tmp_path / "w")["enabled"] is True


def test_the_web_search_counts_the_parts_that_run_with_it(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _core(tmp_path / "w", profiles=_SEARCH)
    for profiles, services in (
        ("work", 1),
        ("work,web-search,web-search-mcp", 2),
        ("work,librechat,web-search,web-search-mcp,librechat-websearch", 3),
    ):
        _env(config, f"COMPOSE_PROFILES={profiles}\n")
        row = _search_row(config, tmp_path / "w")
        assert (row["services"], row["modules"]) == (services, services), profiles


def test_an_overlay_target_follows_the_profile_of_the_installed_core(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx,librechat,librechat-websearch\n")
    _core(tmp_path / "new", profiles=_SEARCH)
    _core(tmp_path / "old", profiles=_CHAT_SEARCH)
    group = modules.installed_group
    assert group("web-search", str(config), str(tmp_path / "new")) == ("web-search", True)
    assert group("web-search", str(config), str(tmp_path / "old")) == (
        "librechat-websearch",
        True,
    )
    # A profile no switchable module of this list names is what it says.
    assert group("litellm", str(config), str(tmp_path / "new")) == ("litellm", False)


# -- the memory --------------------------------------------------------------------------


def test_the_memory_is_a_plain_switch() -> None:
    assert module_setup_flags(ModuleSetup("memory", True)) == ["--enable-memory=true"]
    assert module_setup_flags(ModuleSetup("memory", False)) == ["--enable-memory=false"]
    with pytest.raises(ValueError, match="no image variant"):
        module_setup_flags(ModuleSetup("memory", True, "cpu"))
    with pytest.raises(ValueError, match="takes no public URL"):
        module_setup_flags(ModuleSetup("memory", True, public_url="https://m.example.org"))


def test_the_memory_is_switched_on_a_core_that_ships_it(tmp_path: Path) -> None:
    config = tmp_path / "config"
    _env(config, "COMPOSE_PROFILES=nginx\n")
    _core(tmp_path / "new", profiles=("memory",))
    _core(tmp_path / "old", profiles=("localai",))
    new = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "new"))}
    old = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "old"))}
    assert (new["memory"]["switchable"], new["memory"]["enabled"]) == (True, False)
    assert new["memory"]["link"] == ""
    assert "memory-editor" in str(new["memory"]["note"])
    assert old["memory"]["switchable"] is False
    assert "too old" in str(old["memory"]["problem"])
    modules.check_enable("memory", str(config), str(tmp_path / "new"))
    with pytest.raises(modules.ModuleError, match="has no Memory"):
        modules.check_enable("memory", str(config), str(tmp_path / "old"))

    _env(config, "COMPOSE_PROFILES=nginx,memory\n")
    on = {r["name"]: r for r in modules.state(str(config), str(tmp_path / "new"))}
    assert on["memory"]["enabled"] is True
    assert on["memory"]["link"] == "/settings/installation#installation-memory"


# -- docling -------------------------------------------------------------------------------


def _core_with_docling(tmp_path: Path) -> str:
    _core(tmp_path / "w", profiles=("rag", "rag-docling"))
    return str(tmp_path / "w")


def _jobs(config_dir: Path, text: str) -> None:
    path = config_dir / "ai" / "rag" / "catalog" / "jobs.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_docling_is_a_plain_switch_of_the_core() -> None:
    assert module_setup_flags(ModuleSetup("rag-docling", True)) == ["--enable-rag-docling=true"]
    assert module_setup_flags(ModuleSetup("rag-docling", False)) == ["--enable-rag-docling=false"]


def test_docling_needs_the_rag_system_and_a_core_that_ships_it(tmp_path: Path) -> None:
    workspace = _core_with_docling(tmp_path)
    _env(tmp_path, "COMPOSE_PROFILES=nginx\n")
    with pytest.raises(modules.ModuleError, match="needs RAG System"):
        modules.check_enable("rag-docling", str(tmp_path), workspace)
    _env(tmp_path, "COMPOSE_PROFILES=rag\n")
    modules.check_enable("rag-docling", str(tmp_path), workspace)
    with pytest.raises(modules.ModuleError, match="has no Docling"):
        modules.check_enable("rag-docling", str(tmp_path), str(tmp_path / "older"))


def test_the_docling_row_offers_no_deletion(tmp_path: Path) -> None:
    workspace = _core_with_docling(tmp_path)
    _env(tmp_path, "COMPOSE_PROFILES=rag,rag-docling\n")
    row = next(r for r in modules.state(str(tmp_path), workspace) if r["name"] == "rag-docling")
    assert (row["enabled"], row["switchable"], row["can_delete"]) == (True, True, False)
    for scope in ("data", "all"):
        with pytest.raises(modules.ModuleError, match="no data or settings"):
            modules.validate_scope(
                "rag-docling", scope, "rag-docling", workspace, config_dir=str(tmp_path)
            )
    info = asyncio.run(
        modules.module_info("rag-docling", workspace_dir=workspace, config_dir=str(tmp_path))
    )
    assert info["available"] is False


@pytest.mark.parametrize(
    ("catalog", "named"),
    [
        ("jobs:\n- id: a\n  extraction: {engine: docling, fallback: true}\n- id: b\n", "a"),
        ("defaults: {extraction: {engine: docling}}\njobs:\n- id: a\n- id: b\n"
         "  extraction: {engine: tika}\n- id: c\n  enabled: false\n", "a, c"),
    ],
)
def test_docling_stays_on_while_jobs_read_with_it(
    tmp_path: Path, catalog: str, named: str
) -> None:
    _jobs(tmp_path, catalog)
    with pytest.raises(modules.ModuleError, match=f"without it: {named}\\."):
        modules.validate_scope("rag-docling", "keep", None, "/w", config_dir=str(tmp_path))
    # The RAG system goes with its ingester, so no job is left that could fail.
    assert modules.validate_scope("rag", "keep", None, "/w", config_dir=str(tmp_path)) == "keep"


@pytest.mark.parametrize("catalog", [None, "jobs: [", "jobs:\n- id: a\n- nonsense\n"])
def test_docling_goes_off_when_no_job_needs_it(tmp_path: Path, catalog: str | None) -> None:
    if catalog is not None:
        _jobs(tmp_path, catalog)
    scope = modules.validate_scope("rag-docling", "keep", None, "/w", config_dir=str(tmp_path))
    assert scope == "keep"


def test_whether_the_ingester_has_docling_is_read_from_its_settings(tmp_path: Path) -> None:
    settings = tmp_path / "ai" / "rag" / ".env"
    settings.parent.mkdir(parents=True)
    settings.write_text("QI_DOCLING_URL=http://qdrant-ingest-docling:5001\n", encoding="utf-8")
    _env(tmp_path, "COMPOSE_PROFILES=nginx\n")
    assert docling_configured(str(tmp_path)) is None
    _env(tmp_path, "COMPOSE_PROFILES=rag\n")
    assert docling_configured(str(tmp_path)) is True
    settings.write_text("QI_DOCLING_URL=\n", encoding="utf-8")
    assert docling_configured(str(tmp_path)) is False

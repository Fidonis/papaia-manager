"""The manager against the core's real code: what it asks of `setup` and `render-preview` is what
they do.

The Modules tab drives the core's `setup` with the options of one module, asks `module-info`
what a module holds and `module-purge` to delete it, and the Overlay tab asks its `render-preview`
command for the effective result of a draft. These tests load the core's own tables, run its real
commands in a throwaway copy of the checkout, and compare. A drift between the two is a switch that
stores nothing, a variant the core refuses, a list of overlay targets that no longer matches what
the render merges, a preview the page can't read, or a dialog that offers to delete what the core
would refuse to.

They need the core's checkout and are skipped without it. Point `PAPAIA_SRC` at a checkout of
`Fidonis/papaia` that has `render-preview`, `module-info` and `module-purge` (Fidonis/papaia#238),
for example `C:\\Projects\\fidonis\\papaia`. Repeat them when either side's option names, targets
or the documents the commands print change.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

_SRC = os.environ.get("PAPAIA_SRC", "")


def _core_has_the_commands() -> bool:
    source = Path(_SRC) / "tools" / "lib" / "cli.py"
    if not (_SRC and source.is_file()):
        return False
    text = source.read_text(encoding="utf-8")
    return all(name in text for name in ("render-preview", "module-info", "module-purge"))


pytestmark = pytest.mark.skipif(
    not _core_has_the_commands(),
    reason="PAPAIA_SRC does not point at a checkout of the core that has render-preview "
    "and the module commands",
)

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-config-contract-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-config-contract-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from app.core import ctl, gateway  # noqa: E402
from app.core import knowledge_map as km  # noqa: E402
from app.core.config import modules, overlay, preview, service  # noqa: E402
from app.core.ctl import (  # noqa: E402
    GatewaySetup,
    ModuleSetup,
    SmtpSetup,
    run_gateway_setup,
    run_module_info,
    run_module_purge,
    run_module_setup,
    run_smtp_setup,
)
from app.core.mail.settings import load_mail_settings  # noqa: E402
from app.core.rag import docling_configured  # noqa: E402


@pytest.fixture(scope="module")
def core() -> Iterator[dict[str, ModuleType]]:
    """The core's own modules, imported off the checkout and forgotten afterwards."""
    tools = str(Path(_SRC) / "tools")
    sys.path.insert(0, tools)
    try:
        yield {
            "gpu_detect": importlib.import_module("lib.gpu_detect"),
            "gen_override": importlib.import_module("lib.gen_override"),
            "render_core": importlib.import_module("lib.render_core"),
            "modules": importlib.import_module("lib.modules"),
            "resolve": importlib.import_module("lib.resolve"),
        }
    finally:
        sys.path.remove(tools)
        for name in [n for n in sys.modules if n == "lib" or n.startswith("lib.")]:
            del sys.modules[name]


def _installed(name: str) -> modules.ModuleDef:
    """The module as the core under test ships it (`PAPAIA_SRC` need not be named `papaia`)."""
    with tempfile.TemporaryDirectory(prefix="papaia-config-contract-ws-") as workspace:
        shutil.copytree(
            Path(_SRC) / "src",
            Path(workspace) / "papaia" / "src",
            ignore=shutil.ignore_patterns(".venv", "__pycache__", "node_modules", ".env"),
        )
        return modules.installed(modules.SWITCHABLE[name], workspace)


# -- the tables the manager mirrors --------------------------------------------------------


def _absent(core: dict[str, ModuleType]) -> set[str]:
    """The modules of this list the core under test does not list: the two model gateways of a
    core without agentgateway, and the memory of a core older than 1.16.0."""
    newer = {m.name for m in modules.MODULES if m.only_with_core_entry} | {"memory"}
    return newer - set(core["modules"].MODULES)


def _targets(core: dict[str, ModuleType]) -> list[overlay.OverlayTarget]:
    """The overlay targets the page offers on this core."""
    rendered = set(core["render_core"].BASE_RENDER_TARGETS)
    return [t for t in overlay.TARGETS if not t.needs_render_target or t.path in rendered]


def test_the_variants_the_page_offers_are_variants_the_core_has(
    core: dict[str, ModuleType],
) -> None:
    catalogue = set(core["gpu_detect"].VARIANTS)
    assert set(ctl.LOCALAI_VARIANTS) | set(modules.HOST_ONLY_VARIANTS) == catalogue
    assert set(ctl.LOCALAI_VARIANTS).isdisjoint(modules.HOST_ONLY_VARIANTS)
    # The voice catalogue is the core's accelerator mapping plus the pinned CPU image.
    voice_catalogue = set(core["gen_override"]._VOICE_VARIANT_FRAGMENT) | {"cpu"}
    assert set(ctl.VOICE_VARIANTS) == voice_catalogue
    assert set(modules.VARIANT_LABELS) == set(ctl.LOCALAI_VARIANTS) | set(ctl.VOICE_VARIANTS)


def test_the_core_only_looks_at_the_devices_of_the_host_for_the_variant_left_out(
    core: dict[str, ModuleType], tmp_path: Path
) -> None:
    """Why `vulkan` is host-only: its fragment depends on /dev. The others do not."""
    fragment = core["gpu_detect"].compose_fragment
    nothing = tmp_path / "dev"
    nothing.mkdir()
    for variant in ctl.LOCALAI_VARIANTS:
        assert fragment(variant, nothing) == fragment(variant, tmp_path), variant
    (tmp_path / "dri").mkdir()
    assert fragment("vulkan", nothing) != fragment("vulkan", tmp_path)


def test_the_overlay_targets_are_all_of_the_cores_render_targets(
    core: dict[str, ModuleType],
) -> None:
    mine = {t.path for t in _targets(core)} | set(overlay.OTHER_RENDER_TARGETS)
    assert mine == set(core["render_core"].BASE_RENDER_TARGETS)


def test_a_file_below_a_directory_target_is_listed_as_used_exactly_when_the_core_renders_it(
    core: dict[str, ModuleType], checkout_copy: Path, tmp_path: Path
) -> None:
    """The Overlay tab's "used" or "ignored" below `ai/localai/models` and the Keycloak theme
    against the core's own `_render_dir`: a shipped name, an operator's own model YAML, and the
    names the core leaves alone."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "papaia").symlink_to(checkout_copy, target_is_directory=True)
    src = checkout_copy / "src"
    models = "ai/localai/models"
    theme = "infra/keycloak/themes/papaia"
    shipped_model = min(p.name for p in (src / models).glob("*.yaml"))
    shipped_theme = min(
        p.relative_to(src).as_posix() for p in (src / theme).rglob("*.properties")
    )
    config = tmp_path / "config"
    overlay_files = {
        f"{models}/{shipped_model}": "x-contract: shipped\n",
        f"{models}/my-own-model.yaml": "name: my-own-model\nx-contract: own\n",
        f"{models}/my.yml": "name: my\n",
        f"{models}/notes.txt": "notes\n",
        f"{models}/sub/x.yaml": "name: x\n",
        f"{models}/.hidden.yaml": "name: hidden\n",
        shipped_theme: "contract=shipped\n",
        f"{theme}/login/resources/img/customer-logo.svg": "<svg/>\n",
    }
    for rel, text in overlay_files.items():
        path = config / "overlay" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    for target in (models, theme):
        core["render_core"]._render_dir(target, checkout_copy, config, [])

    listed = {
        item["path"]: item["note"]
        for item in overlay.other_files(str(config), str(workspace))
        if item["path"].startswith((f"{models}/", f"{theme}/"))
    }
    # Dotfiles are not listed at all; the core does not render them either.
    assert set(listed) == {rel for rel in overlay_files if "/." not in rel}
    assert not (config / models / ".hidden.yaml").exists()
    for rel, note in listed.items():
        rendered = config / rel
        if note == "used by the render, not editable here":
            assert rendered.is_file(), rel
            assert "contract" not in overlay_files[rel] or "contract" in rendered.read_text(
                encoding="utf-8"
            ), rel
        else:
            assert note.startswith("ignored by the render"), rel
            assert not rendered.exists(), rel
    assert listed[f"{models}/my-own-model.yaml"] == "used by the render, not editable here"


def test_the_profiles_of_the_overlay_targets_and_the_modules_exist_in_the_compose_files(
    core: dict[str, ModuleType], checkout_copy: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    shutil.copytree(checkout_copy, workspace / "papaia")
    absent = _absent(core)
    wanted: set[str] = set()
    for module in modules.SWITCHABLE.values():
        if module.name in absent:
            continue
        definition = modules.installed(module, str(workspace))
        wanted |= {definition.profile, *definition.parts}
    for target in _targets(core):
        module_of = next(
            (m for m in modules.SWITCHABLE.values() if m.profile == target.profile), None
        )
        wanted.add(
            modules.installed(module_of, str(workspace)).profile if module_of else target.profile
        )
    for profile in wanted:
        services, _ = modules.service_count(str(workspace), profile)
        assert services > 0, profile


def test_the_flags_the_manager_passes_are_options_the_core_knows(
    core: dict[str, ModuleType],
) -> None:
    text = (Path(_SRC) / "tools" / "lib" / "cli.py").read_text(encoding="utf-8")
    if "memory" not in _absent(core):
        for item in ctl.module_setup_flags(ModuleSetup("memory", True)):
            assert f'"{item.split("=", 1)[0]}"' in text, item
    for flag in (
        "--enable-librechat",
        "--enable-local-ai",
        "--enable-web-search",
        "--enable-rag",
        "--enable-voice",
        "--enable-knowledge-map",
        "--enable-connect",
        "--enable-smtp",
        "--localai-variant",
        "--voice-variant",
        "--module",
        "--data",
        "--config",
        "--operator-files",
    ):
        assert f'"{flag}"' in text, flag
    specs = (
        ModuleSetup("librechat", False),
        ModuleSetup("localai", True, "cpu"),
        ModuleSetup("web-search", False),
        ModuleSetup("rag", True),
        ModuleSetup("voice", True, "nvidia"),
        ModuleSetup("knowledge-map", True),
        ModuleSetup("connect", False),
    )
    for spec in specs:
        for item in ctl.module_setup_flags(spec):
            assert f'"{item.split("=", 1)[0]}"' in text, item
    for item in ctl.smtp_setup_flags(SmtpSetup(enable=True)):
        assert f'"{item.split("=", 1)[0]}"' in text, item
    # A core with a choice of model gateway: the manager passes these only to such a core.
    if '"--model-gateway"' in text:
        specs = (ModuleSetup("litellm", True, public_url="https://llm.test"),)
        for item in ctl.module_setup_flags(specs[0]):
            assert f'"{item.split("=", 1)[0]}"' in text, item
        for item in ctl.gateway_setup_flags(ctl.GatewaySetup("agentgateway")):
            assert f'"{item.split("=", 1)[0]}"' in text, item
    assert '"render-preview"' in text
    assert '"module-info"' in text and '"module-purge"' in text
    assert preview.COMMAND == "render-preview"


def _core_asks_about_forwards() -> bool:
    source = Path(_SRC) / "tools" / "lib" / "gateway_address.py"
    return source.is_file() and ctl.GATEWAY_FORWARDS_FLAG in source.read_text(encoding="utf-8")


_needs_forwards = pytest.mark.skipif(
    not _core_asks_about_forwards(),
    reason="this core does not ask about forwards of an own reverse proxy",
)


@_needs_forwards
def test_the_confirmation_about_an_own_proxy_is_named_as_the_core_names_it(
    core: dict[str, ModuleType],
) -> None:
    address = importlib.import_module("lib.gateway_address")
    assert ctl.GATEWAY_FORWARDS_FLAG == address.FORWARDS_FLAG
    assert modules.FORWARDS_SETTING == address.FORWARDS_KEY
    assert modules.FORWARDS_NAMES.split(", ") == [
        address.LITELLM,
        address.NAME,
        address.AGENTGATEWAY,
    ]


def test_the_modules_the_manager_can_delete_are_the_modules_the_core_knows(
    core: dict[str, ModuleType],
) -> None:
    known = core["modules"].MODULES
    absent = _absent(core)
    assert {name for name, m in known.items() if not m.mandatory} == (
        set(ctl.PURGE_MODULES) - absent
    )
    for name in set(modules.SWITCHABLE) - modules.WITHOUT_PURGE - absent:
        assert known[name].profile == _installed(name).profile, name
    # The mandatory components are the rows without a switch, and the chat is a module the
    # core lists (the row's own check for an older core).
    assert {name for name, m in known.items() if m.mandatory} == {
        m.name for m in modules.MODULES if m.mandatory and m.name not in absent
    }
    assert {m.name for m in modules.MODULES if m.needs_core_entry} - absent <= set(known)


def test_what_the_core_takes_out_with_the_chat_is_what_the_manager_stops_with_it(
    core: dict[str, ModuleType],
) -> None:
    """`setup --enable-librechat=false` drops the chat's web search too; the switch-off stops
    both first. Up to core 1.15 that is the whole web search, refused without the chat; from
    1.16 it is the chat's part of it."""
    resolve = core["resolve"]
    chat = modules.SWITCHABLE["librechat"]
    search = _installed("web-search")
    assert chat.profile == resolve.CHAT_PROFILE
    if not hasattr(resolve, "WEB_SEARCH_NAMES"):
        assert set(chat.takes_along) == {resolve._WEB_SEARCH_PROFILE}  # noqa: SLF001
        assert search.needs_profile == resolve.CHAT_PROFILE
        return
    assert set(chat.takes_along) == {resolve.CHAT_WEB_SEARCH_PROFILE}
    assert search.needs_profile == ""
    assert search.profile == resolve.WEB_SEARCH_PROFILE
    assert set(search.parts) == {
        resolve.WEB_SEARCH_MCP_PROFILE,
        resolve.CHAT_WEB_SEARCH_PROFILE,
    }
    # Every name an installation may still list for it.
    assert {search.profile, *search.former_profiles} == set(resolve.WEB_SEARCH_NAMES)


def test_every_module_whose_data_can_be_deleted_may_be_stopped_with_its_volumes(
    core: dict[str, ModuleType],
) -> None:
    """A switch-off that deletes the data starts with `stop --clean-up --volumes`, which the
    core limits to a list of profiles of its own; a module missing there fails at once."""
    text = (Path(_SRC) / "tools" / "lib" / "sh" / "lifecycle.sh").read_text(encoding="utf-8")
    match = re.search(r'^_VOLUME_DELETE_PROFILES="([^"]*)"', text, re.MULTILINE)
    assert match is not None
    deletable = set(match.group(1).split())
    for name in set(ctl.PURGE_MODULES) - _absent(core):
        definition = _installed(name)
        stopped = {definition.profile, *definition.parts, *definition.takes_along}
        assert stopped - modules.WITHOUT_PURGE <= deletable, name


def test_the_operator_files_the_dialog_names_are_the_ones_the_core_deletes(
    core: dict[str, ModuleType],
) -> None:
    with_files = {n for n, m in core["modules"].MODULES.items() if m.operator_files}
    assert with_files == set(ctl.OPERATOR_FILE_MODULES)
    assert set(modules.operator_file_labels()) == set(
        core["modules"].MODULES["knowledge-map"].operator_files
    )


def test_the_addons_that_block_the_rag_system_are_the_ones_the_core_names(
    core: dict[str, ModuleType],
) -> None:
    resolve = core["resolve"]
    # Public since papAIa 1.16.0, underscored before.
    named = getattr(resolve, "RAG_CONFLICTING_ADDONS", None) or resolve._RAG_CONFLICTING_ADDONS  # noqa: SLF001
    assert set(modules.RAG_CONFLICTING_ADDONS) == set(named)


def _seconds(value: object) -> float:
    """A Compose duration (`300s`, `1m30s`) in seconds, or the default of `${VAR:-300s}`."""
    text = str(value)
    default = re.fullmatch(r"\$\{\w+:?-([^}]*)\}", text)
    if default:
        text = default.group(1)
    units = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001, "us": 0.000001}
    return sum(float(n) * units[u] for n, u in re.findall(r"([\d.]+)(ms|us|h|m|s)", text))


def _start_periods() -> dict[str, float]:
    """The longest healthcheck start period among each profile's services in the core."""
    longest: dict[str, float] = {}
    for path in (Path(_SRC) / "src").rglob("docker-compose*.yml"):
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for definition in (document.get("services") or {}).values():
            period = _seconds((definition.get("healthcheck") or {}).get("start_period", "0s"))
            for profile in definition.get("profiles") or ():
                longest[profile] = max(longest.get(profile, 0.0), period)
    return longest


def test_what_may_still_be_loading_is_what_the_core_starts_for_longer_than_a_job_waits() -> None:
    """A group the core gives a start period beyond the job's wait is still starting when the
    wait ends; the job only finishes for it if the module or target says `slow_start`."""
    periods = _start_periods()
    assert periods["voice"] > service.HEALTH_TIMEOUT_SECONDS
    for module in modules.MODULES:
        expected = periods.get(module.profile, 0.0) > service.HEALTH_TIMEOUT_SECONDS
        assert module.slow_start is expected, module.name
        # A job waits for the parts of a module without that allowance.
        for part in module.parts:
            assert periods.get(part, 0.0) <= service.HEALTH_TIMEOUT_SECONDS, part
    for target in overlay.TARGETS:
        expected = periods.get(target.profile, 0.0) > service.HEALTH_TIMEOUT_SECONDS
        assert target.slow_start is expected, target.key


# -- a real deployment -------------------------------------------------------------------------


@pytest.fixture(scope="module")
def checkout_copy() -> Iterator[Path]:
    """A copy of the core's tools and compose files, so a `setup` run writes its `src/**/.env`
    into a directory of its own and never into the checkout under test."""
    root = Path(tempfile.mkdtemp(prefix="papaia-config-contract-core-"))
    for name in ("tools", "src", "VERSION", "ADDON_API"):
        source = Path(_SRC) / name
        if source.is_dir():
            shutil.copytree(
                source,
                root / name,
                ignore=shutil.ignore_patterns(
                    ".venv",
                    "__pycache__",
                    ".pytest_cache",
                    ".ruff_cache",
                    "tests",
                    ".env",
                    "node_modules",
                ),
            )
        elif source.is_file():
            shutil.copy2(source, root / name)
    yield root
    shutil.rmtree(root, ignore_errors=True)


class _Deployment:
    """A throwaway deployment: a workspace holding a copy of the core, and a config directory."""

    def __init__(self, template: Path, base: Path) -> None:
        self.workspace = base / "workspace"
        self.repo = self.workspace / "papaia"
        shutil.copytree(template, self.repo)
        self.config = base / "config"

    def setup(self, *flags: str) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.repo / "tools")
        env["PAPAIA_CONFIG_DIR"] = str(self.config)
        done = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-m",
                "lib.cli",
                "--repo-root",
                str(self.repo),
                "--config-dir",
                str(self.config),
                "setup",
                *flags,
            ],
            env=env,
            capture_output=True,
            text=True,
            cwd=str(self.repo / "tools"),
            check=False,
        )
        assert done.returncode == 0, done.stderr[-800:]

    def env(self, relative: str) -> dict[str, str]:
        values: dict[str, str] = {}
        for line in (self.config / relative).read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
        return values

    def profiles(self) -> set[str]:
        return set(self.env(".env")["COMPOSE_PROFILES"].split(","))


@pytest.fixture
def deployment(checkout_copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Deployment:
    # `run_module_setup` starts `python3`; this machine's interpreter is the one under test.
    original = asyncio.create_subprocess_exec

    async def spawn(*argv: str, **kwargs: Any) -> Any:
        first = sys.executable if argv and argv[0] == "python3" else argv[0]
        return await original(first, *argv[1:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    made = _Deployment(checkout_copy, tmp_path)
    made.setup(
        "--app-host=https://papaia.test", "--enable-web-search=false", "--enable-local-ai=false"
    )
    return made


async def _apply(made: _Deployment, spec: ModuleSetup) -> tuple[int, str, str]:
    return await run_module_setup(
        spec, workspace_dir=str(made.workspace), config_dir=str(made.config), limit=120
    )


async def test_switching_localai_on_stores_the_profile_and_the_variant(
    deployment: _Deployment,
) -> None:
    assert "localai" not in deployment.profiles()
    code, _, err = await _apply(deployment, ModuleSetup("localai", True, "intel"))
    assert code == 0, err
    assert "localai" in deployment.profiles()
    assert deployment.env(".env")["LOCALAI_IMAGE_VARIANT"] == "intel"
    # What the manager reads back is what the core stored.
    assert "localai" in modules.active(str(deployment.config))
    assert modules.stored_variant(str(deployment.config)) == "intel"
    mirrored = (deployment.config / "deployment.yaml").read_text(encoding="utf-8")
    assert "localai" in mirrored


async def test_switching_localai_off_removes_the_profile_and_keeps_the_variant(
    deployment: _Deployment,
) -> None:
    await _apply(deployment, ModuleSetup("localai", True, "nvidia-cuda-12"))
    before = deployment.profiles() - {"localai"}
    code, _, err = await _apply(deployment, ModuleSetup("localai", False))
    assert code == 0, err
    assert deployment.profiles() == before
    assert deployment.env(".env")["LOCALAI_IMAGE_VARIANT"] == "nvidia-cuda-12"


async def test_switching_localai_changes_what_litellm_reads(deployment: _Deployment) -> None:
    """Why the LocalAI switch recreates LiteLLM: the core renders LocalAI's models into LiteLLM's
    `model_list` while the profile is on (papAIa 1.9.0 and newer)."""
    example = deployment.repo / "src" / "ai" / "litellm" / ".env.example"
    if "LOCALAI_API_KEY" not in example.read_text(encoding="utf-8"):
        pytest.skip("this core does not generate LocalAI's entries of LiteLLM's model_list")
    shipped = sorted((deployment.repo / "src" / "ai" / "localai" / "models").glob("*.yaml"))[0]
    model = yaml.safe_load(shipped.read_text(encoding="utf-8"))
    downloads = deployment.config / "overlay" / "ai" / "localai" / "models.txt"
    downloads.parent.mkdir(parents=True, exist_ok=True)
    downloads.write_text(f"https://models.test/{model['parameters']['model']}\n", encoding="utf-8")

    async def listed() -> set[str]:
        result = await preview.run(
            workspace_dir=str(deployment.workspace),
            config_dir=str(deployment.config),
            target_path="ai/litellm/config.yaml",
            draft="",
        )
        assert result.ok, result.error
        rendered = yaml.safe_load(result.current) or {}
        return {entry["model_name"] for entry in rendered.get("model_list") or []}

    assert model["name"] not in await listed()
    code, _, err = await _apply(deployment, ModuleSetup("localai", True, "cpu"))
    assert code == 0, err
    assert model["name"] in await listed()
    assert deployment.env("ai/litellm/.env")["LOCALAI_API_KEY"]
    assert modules.SWITCHABLE["localai"].recreate == ("litellm", "agentgateway")
    code, _, err = await _apply(deployment, ModuleSetup("localai", False))
    assert code == 0, err
    assert model["name"] not in await listed()


async def test_web_search_adds_its_profile_and_its_parts_and_touches_no_other(
    deployment: _Deployment,
) -> None:
    before = deployment.profiles()
    search = modules.installed(modules.SWITCHABLE["web-search"], str(deployment.workspace))
    code, _, err = await _apply(deployment, ModuleSetup("web-search", True))
    assert code == 0, err
    # The chat and the workplace are on in a fresh installation.
    assert deployment.profiles() == before | {search.profile, *search.parts}
    code, _, err = await _apply(deployment, ModuleSetup("web-search", False))
    assert code == 0, err
    assert deployment.profiles() == before


@_needs_forwards
async def test_behind_an_own_proxy_the_core_moves_to_agentgateway_with_the_operators_word_only(
    deployment: _Deployment,
) -> None:
    deployment.setup("--reverse-proxy-provider=external_proxy", "--model-gateway=litellm")
    config, workspace = str(deployment.config), str(deployment.workspace)

    async def choose(spec: GatewaySetup) -> tuple[int, str, str]:
        return await run_gateway_setup(
            spec, workspace_dir=workspace, config_dir=config, limit=120
        )

    assert modules.forwards_confirmation_needed(config, workspace)
    code, _, err = await choose(GatewaySetup("agentgateway"))
    # The core's status for a refused setup: nothing has been written.
    assert code == 4 and ctl.GATEWAY_FORWARDS_FLAG in err, err
    assert gateway.active_gateway(config) == "litellm"

    code, _, err = await choose(GatewaySetup("agentgateway", forwards_removed=True))
    assert code == 0, err
    assert gateway.active_gateway(config) == "agentgateway"
    assert deployment.env(".env")[modules.FORWARDS_SETTING] == "true"

    # On the way back the core drops the word, so it is asked for again.
    code, _, err = await choose(GatewaySetup("litellm"))
    assert code == 0, err
    assert modules.forwards_confirmation_needed(config, workspace)


async def test_docling_is_switched_with_the_rag_system_and_gives_the_ingester_its_address(
    deployment: _Deployment, core: dict[str, ModuleType]
) -> None:
    if not hasattr(core["resolve"], "resolve_rag_docling"):
        pytest.skip("this core has no Docling (papAIa 1.15.0 and newer)")
    config = str(deployment.config)
    code, _, _ = await _apply(deployment, ModuleSetup("rag-docling", True))
    assert code != 0 and "rag-docling" not in deployment.profiles()
    for module in ("rag", "rag-docling"):
        code, _, err = await _apply(deployment, ModuleSetup(module, True))
        assert code == 0, err
    assert {"rag", "rag-docling"} <= deployment.profiles()
    assert docling_configured(config) is True
    rows = {r["name"]: r for r in modules.state(config, str(deployment.workspace))}
    assert (rows["rag-docling"]["enabled"], rows["rag-docling"]["services"]) == (True, 1)
    code, _, err = await _apply(deployment, ModuleSetup("rag-docling", False))
    assert code == 0, err
    assert docling_configured(config) is False
    # Switching the RAG system off takes it along.
    await _apply(deployment, ModuleSetup("rag-docling", True))
    await _apply(deployment, ModuleSetup("rag", False))
    assert not {"rag", "rag-docling"} & deployment.profiles()


async def test_the_revision_follows_what_setup_stored(deployment: _Deployment) -> None:
    first = modules.revision(str(deployment.config))
    await _apply(deployment, ModuleSetup("web-search", True))
    second = modules.revision(str(deployment.config))
    await _apply(deployment, ModuleSetup("web-search", False))
    assert first != second
    assert modules.revision(str(deployment.config)) == first


async def test_the_state_the_page_shows_is_the_state_in_the_deployment(
    deployment: _Deployment,
) -> None:
    await _apply(deployment, ModuleSetup("localai", True, "cpu"))
    rows = {r["name"]: r for r in modules.state(str(deployment.config), str(deployment.workspace))}
    assert rows["localai"]["enabled"] is True
    assert rows["web-search"]["enabled"] is False
    assert rows["localai"]["services"] > 0
    assert rows["web-search"]["services"] > 0 and rows["web-search"]["modules"] > 1


# -- the preview ------------------------------------------------------------------------------


async def test_the_core_previews_a_draft_and_the_page_reads_the_answer(
    deployment: _Deployment,
) -> None:
    assert preview.available(str(deployment.workspace)) is True
    draft = "search:\n  default_lang: de\n"
    result = await preview.run(
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
        target_path="services/searxng/settings.yml",
        draft=draft,
    )
    assert result.ok and result.changed
    assert result.added >= 1
    assert any(d["kind"] == "add" and "de" in d["text"] for d in result.diff)
    # The draft file is gone and nothing was written to the overlay.
    assert list((deployment.config / "manager" / "tmp").iterdir()) == []
    assert not (deployment.config / "overlay" / "services" / "searxng" / "settings.yml").exists()


async def test_a_draft_the_core_cannot_merge_comes_back_with_its_line(
    deployment: _Deployment,
) -> None:
    result = await preview.run(
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
        target_path="ai/librechat/librechat.yaml",
        draft="a: 1\nb: [\n",
    )
    assert result.ok is False
    assert result.line is not None and result.line >= 2
    assert "overlay/ai/librechat/librechat.yaml" in result.error


async def test_every_target_the_page_offers_can_be_previewed_and_what_it_shows_is_the_render(
    deployment: _Deployment,
) -> None:
    for target in overlay.offered(str(deployment.workspace)):
        result = await preview.run(
            workspace_dir=str(deployment.workspace),
            config_dir=str(deployment.config),
            target_path=target.path,
            draft="",
        )
        assert result.ok, target.path
        assert result.changed is False
        assert result.current == (deployment.config / target.path).read_text(encoding="utf-8")


def test_the_preview_is_refused_for_a_target_the_page_does_not_offer(
    deployment: _Deployment,
) -> None:
    """The command exits 2 for it, which the page turns into an error message, not a result."""
    draft = deployment.config / "draft.tmp"
    draft.write_text("a: 1\n", encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "lib.cli",
            "--repo-root",
            str(deployment.repo),
            "--config-dir",
            str(deployment.config),
            "render-preview",
            "--target=../../etc/passwd",
            f"--overlay-file={draft}",
        ],
        env={**os.environ, "PYTHONPATH": str(deployment.repo / "tools")},
        capture_output=True,
        text=True,
        cwd=str(deployment.repo / "tools"),
        check=False,
    )
    assert done.returncode == 2
    assert done.stdout == ""


# -- the RAG system ----------------------------------------------------------------------------


async def test_switching_the_rag_system_on_and_off_edits_one_profile(
    deployment: _Deployment,
) -> None:
    before = deployment.profiles()
    code, _, err = await _apply(deployment, ModuleSetup("rag", True))
    assert code == 0, err
    assert deployment.profiles() == before | {"rag"}
    code, _, err = await _apply(deployment, ModuleSetup("rag", False))
    assert code == 0, err
    assert deployment.profiles() == before


async def test_an_addon_with_the_same_services_is_refused_by_the_core_as_the_page_says(
    deployment: _Deployment,
) -> None:
    (deployment.config / "deployment.yaml").write_text(
        "addons:\n  - name: qdrant-ingest\n    active: true\n    path: /x\n", encoding="utf-8"
    )
    assert modules.conflicting_addons(str(deployment.config)) == ["qdrant-ingest"]
    code, _, err = await _apply(deployment, ModuleSetup("rag", True))
    assert code != 0
    assert "qdrant-ingest" in err
    assert "rag" not in deployment.profiles()


# -- voice ---------------------------------------------------------------------------------------

_VOICE_OVERRIDE = Path("overrides") / "docker-compose.voice-gpu.override.yml"


async def test_switching_voice_on_stores_the_profile_and_the_variant(
    deployment: _Deployment,
) -> None:
    assert "voice" not in deployment.profiles()
    code, _, err = await _apply(deployment, ModuleSetup("voice", True, "nvidia"))
    assert code == 0, err
    assert "voice" in deployment.profiles()
    assert deployment.env(".env")["VOICE_TTS_IMAGE_VARIANT"] == "nvidia"
    # What the manager reads back is what the core stored, and the variant became an image.
    assert "voice" in modules.active(str(deployment.config))
    assert modules.stored_variant(str(deployment.config), "voice") == "nvidia"
    rows = {r["name"]: r for r in modules.state(str(deployment.config), str(deployment.workspace))}
    assert (rows["voice"]["enabled"], rows["voice"]["variant"]) == (True, "nvidia")
    assert "-cu128" in (deployment.config / _VOICE_OVERRIDE).read_text(encoding="utf-8")


async def test_voice_on_the_cpu_needs_no_override_and_the_revision_follows_the_variant(
    deployment: _Deployment,
) -> None:
    code, _, err = await _apply(deployment, ModuleSetup("voice", True, "hipblas"))
    assert code == 0, err
    assert "-rocm" in (deployment.config / _VOICE_OVERRIDE).read_text(encoding="utf-8")
    first = modules.revision(str(deployment.config))
    code, _, err = await _apply(deployment, ModuleSetup("voice", True, "cpu"))
    assert code == 0, err
    assert not (deployment.config / _VOICE_OVERRIDE).exists()
    assert modules.revision(str(deployment.config)) != first


async def test_switching_voice_off_removes_the_profile_and_keeps_the_variant(
    deployment: _Deployment,
) -> None:
    await _apply(deployment, ModuleSetup("voice", True, "hipblas"))
    before = deployment.profiles() - {"voice"}
    code, _, err = await _apply(deployment, ModuleSetup("voice", False))
    assert code == 0, err
    assert deployment.profiles() == before
    assert deployment.env(".env")["VOICE_TTS_IMAGE_VARIANT"] == "hipblas"
    assert modules.stored_variant(str(deployment.config), "voice") == "hipblas"


async def test_the_voice_info_names_the_model_caches_and_asks_nothing(
    deployment: _Deployment,
) -> None:
    info = await modules.module_info(
        "voice", workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
    )
    assert info["available"] is True
    assert info["module"] == "voice" and info["profile"] == "voice"
    assert {"speaches-hf-cache", "chatterbox-hf-cache"} <= {v["key"] for v in info["volumes"]}
    assert not any(question["ask"] for question in info.get("questions", []))


# -- the mail relay ----------------------------------------------------------------------------

_MAIL = SmtpSetup(
    enable=None,
    host="smtp.example.org",
    port=587,
    security="starttls",
    user="mailer",
    sender="noreply@example.org",
    password="a-long-password-value",
)


async def _mail(made: _Deployment, spec: SmtpSetup) -> tuple[int, str, str]:
    return await run_smtp_setup(
        spec, workspace_dir=str(made.workspace), config_dir=str(made.config), limit=120
    )


async def test_the_mail_server_is_stored_with_the_relay_off_and_the_profile_stays_off(
    deployment: _Deployment,
) -> None:
    before = deployment.profiles()
    code, _, err = await _mail(deployment, _MAIL)
    assert code == 0, err
    assert deployment.profiles() == before
    assert "smtp" not in deployment.profiles()
    assert modules.mail_configured(str(deployment.config)) is True
    stored = load_mail_settings(str(deployment.config))
    assert (stored.profile_on, stored.host, stored.from_address, stored.has_password) == (
        False,
        "smtp.example.org",
        "noreply@example.org",
        True,
    )


async def test_the_relay_is_switched_on_with_the_stored_settings_and_off_keeping_them(
    deployment: _Deployment,
) -> None:
    await _mail(deployment, _MAIL)
    code, _, err = await _mail(deployment, SmtpSetup(enable=True))
    assert code == 0, err
    assert "smtp" in deployment.profiles()
    code, _, err = await _mail(deployment, SmtpSetup(enable=False))
    assert code == 0, err
    assert "smtp" not in deployment.profiles()
    stored = load_mail_settings(str(deployment.config))
    assert stored.configured and stored.has_password


async def test_the_relay_without_a_mail_server_is_refused_by_the_core_as_the_page_says(
    deployment: _Deployment,
) -> None:
    assert modules.mail_configured(str(deployment.config)) is False
    code, _, err = await _mail(deployment, SmtpSetup(enable=True))
    assert code != 0
    assert "smtp-host" in err
    assert "smtp" not in deployment.profiles()


# -- what a module holds and what deleting it does ----------------------------------------------


async def test_the_info_names_the_volumes_the_dialog_lists(deployment: _Deployment) -> None:
    info = await modules.module_info(
        "rag", workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
    )
    assert info["available"] is True
    assert info["module"] == "rag" and info["profile"] == "rag"
    assert info["settings_need_data"] is True
    assert info["volumes"], "the RAG system keeps its vectors in a volume"
    for volume in info["volumes"]:
        assert volume["name"].endswith("_" + volume["key"])
        assert volume["exists"] in (True, False, None)
    assert info["settings"]["dirs"]


async def test_every_module_answers_the_info_the_dialog_reads(
    core: dict[str, ModuleType], deployment: _Deployment
) -> None:
    for name in set(ctl.PURGE_MODULES) - _absent(core):
        code, out, err = await run_module_info(
            name, workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
        )
        assert code == 0, (name, err)
        document = json.loads(out)
        assert {"module", "profile", "active", "volumes", "settings", "settings_need_data"} <= set(
            document
        )
        assert {"dirs", "root_keys", "files", "regenerates_secrets"} <= set(document["settings"])


# -- the memory ----------------------------------------------------------------------------------


async def test_switching_the_memory_on_and_off_stores_the_profile(
    deployment: _Deployment, core: dict[str, ModuleType]
) -> None:
    if "memory" in _absent(core):
        pytest.skip("this core has no memory")
    before = deployment.profiles()
    code, _, err = await _apply(deployment, ModuleSetup("memory", True))
    assert code == 0, err
    assert deployment.profiles() == before | {"memory"}
    rows = {r["name"]: r for r in modules.state(str(deployment.config), str(deployment.workspace))}
    assert rows["memory"]["enabled"] is True and rows["memory"]["switchable"] is True
    code, _, err = await _apply(deployment, ModuleSetup("memory", False))
    assert code == 0, err
    assert deployment.profiles() == before


# -- the knowledge map ---------------------------------------------------------------------------


async def test_switching_the_map_on_stores_the_profile_and_generates_its_secrets(
    deployment: _Deployment,
) -> None:
    assert "knowledge-map" not in deployment.profiles()
    code, _, err = await _apply(deployment, ModuleSetup("knowledge-map", True))
    assert code == 0, err
    assert "knowledge-map" in deployment.profiles()
    secrets = deployment.env("ai/knowledge-map/.env")
    assert secrets["KM_ADMIN_TOKEN"] and not secrets["KM_ADMIN_TOKEN"].startswith("GENERATE_")
    # What the AI map page reads to reach the map server's admin API.
    assert km.active(str(deployment.config)) is True
    assert km.admin_token(str(deployment.config)) == secrets["KM_ADMIN_TOKEN"]


async def test_the_operator_files_go_only_on_their_own_request(deployment: _Deployment) -> None:
    await _apply(deployment, ModuleSetup("knowledge-map", True))
    for path in modules.operator_file_labels():
        target = deployment.config / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# mine\n", encoding="utf-8")
    await _apply(deployment, ModuleSetup("knowledge-map", False))
    info = await modules.module_info(
        "knowledge-map", workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
    )
    assert {f["path"] for f in info["operator_files"] if f["exists"]} == set(
        modules.operator_file_labels()
    )

    code, _, err = await run_module_purge(
        "knowledge-map",
        data=False,
        config=True,
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
    )
    assert code == 0, err
    for path in modules.operator_file_labels():
        assert (deployment.config / path).is_file(), path

    code, out, err = await run_module_purge(
        "knowledge-map",
        data=False,
        config=False,
        operator_files=True,
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
    )
    assert code == 0, err
    for path in modules.operator_file_labels():
        assert not (deployment.config / path).exists(), path
        assert path in out


async def test_a_module_that_is_still_on_is_not_purged(deployment: _Deployment) -> None:
    await _apply(deployment, ModuleSetup("rag", True))
    code, _, err = await run_module_purge(
        "rag",
        data=True,
        config=True,
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
    )
    assert code == 3
    assert "still switched on" in err


async def test_the_rag_settings_are_not_deleted_without_the_data(deployment: _Deployment) -> None:
    code, _, err = await run_module_purge(
        "rag",
        data=False,
        config=True,
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
    )
    assert code == 3
    assert "together with its data" in err


async def test_deleting_the_relays_settings_empties_what_the_page_calls_configured(
    deployment: _Deployment,
) -> None:
    await _mail(deployment, _MAIL)
    assert modules.mail_configured(str(deployment.config)) is True
    code, out, err = await run_module_purge(
        "mail",
        data=False,
        config=True,
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
    )
    assert code == 0, err
    assert "upstream-password" in out
    assert modules.mail_configured(str(deployment.config)) is False
    assert load_mail_settings(str(deployment.config)).has_password is False


# -- the answers to what `setup` asks -----------------------------------------------------------


async def test_the_public_url_the_dialog_collects_is_what_setup_stores(
    deployment: _Deployment,
) -> None:
    code, _, err = await _apply(
        deployment, ModuleSetup("rag", True, public_url="https://qdrant.example.org:9001")
    )
    assert code == 0, err
    assert deployment.env(".env")["QDRANT_PUBLIC_URL"] == "https://qdrant.example.org:9001"
    code, _, err = await _apply(
        deployment, ModuleSetup("localai", True, "cpu", public_url="https://ai.example.org")
    )
    assert code == 0, err
    assert deployment.env(".env")["LOCALAI_PUBLIC_URL"] == "https://ai.example.org"


async def test_a_stack_that_was_set_up_has_no_open_question_and_the_dialog_stays_away(
    deployment: _Deployment,
) -> None:
    info = await modules.module_info(
        "rag", workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
    )
    [question] = info["questions"]
    assert question["ask"] is False
    assert question["option"] == "--qdrant-host"
    assert question["key"] == "QDRANT_PUBLIC_URL"


async def test_deleting_the_settings_opens_the_question_the_dialog_then_asks(
    deployment: _Deployment,
) -> None:
    # Only the settings: the data of a module is never deleted by a test on a machine with Docker.
    await _apply(
        deployment, ModuleSetup("localai", True, "cpu", public_url="https://ai.example.org")
    )
    await _apply(deployment, ModuleSetup("localai", False))
    code, _, err = await run_module_purge(
        "localai",
        data=False,
        config=True,
        workspace_dir=str(deployment.workspace),
        config_dir=str(deployment.config),
    )
    assert code == 0, err
    info = await modules.module_info(
        "localai", workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
    )
    [question] = info["questions"]
    assert question["ask"] is True
    # Derived from the stack's address: behind the bundled proxy the name on its edge (papAIa
    # core 1.10.0, where only the edge publishes ports), before that the port of LocalAI.
    default = question["default"]
    assert default == "https://localai.papaia.test" or default.startswith("https://papaia.test:")
    # The answer the dialog collects is accepted again.
    code, _, err = await _apply(
        deployment, ModuleSetup("localai", True, "cpu", public_url=question["default"])
    )
    assert code == 0, err
    info = await modules.module_info(
        "localai", workspace_dir=str(deployment.workspace), config_dir=str(deployment.config)
    )
    assert info["questions"][0]["ask"] is False


async def test_the_relay_is_switched_on_with_a_full_mail_server_in_one_setup(
    deployment: _Deployment,
) -> None:
    assert modules.mail_configured(str(deployment.config)) is False
    spec = SmtpSetup(**{**_MAIL.__dict__, "enable": True})
    code, _, err = await _mail(deployment, spec)
    assert code == 0, err
    assert "smtp" in deployment.profiles()
    stored = load_mail_settings(str(deployment.config))
    assert (stored.profile_on, stored.host, stored.has_password) == (True, "smtp.example.org", True)

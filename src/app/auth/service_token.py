"""Bearer tokens of other modules for the manager's own operations (`papaia-manager-api`).

Everything else in the manager is used by a signed-in person in a browser session. The
operations the manager offers to the platform (today `rag.uploads/put_document@1`) are called
by other modules instead, with an access token for the audience `MANAGER_API_AUDIENCE`
(`papaia-manager-api` by default). Such a request never reads the session cookie and needs no
CSRF token: the bearer token is the only credential, so a browser that happens to hold a
session cannot be made to call the operation.

The token passes the platform kit's check chain (`papaia_kit.authz.CheckChain`), the same one
every tool server runs: signature against the realm keys (`OIDC_ISSUER_KC_CERTS`), the issuer
the platform catalog names (`identity.issuer` in `platform/services.json`), exactly the own
audience, an `azp` that the azp allow list releases for that audience with the operation's
effect, and the identity kinds the operation admits. The allow list is the file the core's
realm sync writes from the confirmed pairings, `security/manager-api/azp-allowlist.json` in the
configuration directory; while it is missing every token is refused. Each refusal hands one
`papaia.audit/1` row with result `denied` to the manager's outbox.

Not checked here: the revocation list (step 5 of the chain). The kit has no loader for the
signed list yet and the manager does not mount the volume it lives in, so step 5 is disabled
and the short lifetime of the tokens is what limits a revoked identity.
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import httpx
from fastapi import HTTPException, Request, status
from papaia_kit.authz import (
    AuthzDenied,
    AzpAllowList,
    CheckChain,
    Effect,
    IdentityKind,
    JwksCache,
    KeyProvider,
    Principal,
    ServerConfig,
    Trust,
    bearer_token,
)
from papaia_kit.authz import Request as AuthzRequest
from papaia_kit.correlation import CORRELATION_HEADER

from app.config import Settings
from app.core import kit_audit
from app.i18n import gettext as _

log = logging.getLogger(__name__)

ALLOWLIST_PATH = Path("security") / "manager-api" / "azp-allowlist.json"
CATALOG_PATH = Path("platform") / "services.json"
WRITER = "papaia-manager"
MAX_CATALOG_BYTES = 4 * 1024 * 1024
JWKS_TIMEOUT = 5.0


class ServiceAuthUnavailable(Exception):  # noqa: N818 - a state of the deployment
    """The chain cannot be built: no issuer in the catalog, or an allow list it refuses."""


def catalog_issuer(config_dir: str) -> str | None:
    """`identity.issuer` of the platform catalog; None without a readable catalog."""
    path = Path(config_dir) / CATALOG_PATH
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_CATALOG_BYTES:
        return None
    try:
        document = json.loads(raw)
    except ValueError:
        return None
    identity = document.get("identity") if isinstance(document, dict) else None
    issuer = identity.get("issuer") if isinstance(identity, dict) else None
    return issuer if isinstance(issuer, str) and issuer.startswith("https://") else None


def _allowlist(config_dir: str) -> AzpAllowList:
    """The allow list of the core; an empty one (refuse everything) while it is missing."""
    path = Path(config_dir) / ALLOWLIST_PATH
    if not path.is_file():
        return AzpAllowList.from_dict({"version": 1, "audiences": {}})
    try:
        return AzpAllowList.from_file(path)
    except (OSError, ValueError) as exc:
        raise ServiceAuthUnavailable(
            _("The azp allow list of the manager cannot be read (%(error)s).")
            % {"error": type(exc).__name__}
        ) from None


def _fetch_jwks(url: str) -> Callable[[], object]:
    def fetch() -> object:
        response = httpx.get(url, timeout=JWKS_TIMEOUT)
        response.raise_for_status()
        return response.json()

    return fetch


@dataclass
class _Built:
    chain: CheckChain
    key: tuple[str, str, float | None]


class ServiceAuth:
    """Builds the chain from the settings and rebuilds it when the catalog or the list change.

    `keys` and `clock` are for the tests; by default the realm keys are fetched from
    `OIDC_ISSUER_KC_CERTS` and cached by the kit's `JwksCache`.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        keys: KeyProvider | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._settings = settings
        self._keys = keys or JwksCache(_fetch_jwks(settings.oidc_issuer_kc_certs))
        self._clock = clock
        self._built: _Built | None = None
        self._lock = threading.Lock()

    def _state_key(self) -> tuple[str, str, float | None]:
        config_dir = self._settings.papaia_config_dir
        issuer = catalog_issuer(config_dir) or ""
        path = Path(config_dir) / ALLOWLIST_PATH
        try:
            mtime: float | None = path.stat().st_mtime
        except OSError:
            mtime = None
        return (issuer, self._settings.manager_api_audience, mtime)

    def chain(self) -> CheckChain:
        key = self._state_key()
        with self._lock:
            if self._built is not None and self._built.key == key:
                return self._built.chain
            issuer = key[0]
            if not issuer:
                raise ServiceAuthUnavailable(
                    _("The platform catalog names no issuer, so no credential can be checked.")
                )
            config_dir = self._settings.papaia_config_dir
            try:
                config = ServerConfig(
                    audience=self._settings.manager_api_audience,
                    issuer=issuer,
                    trust=Trust.PLATFORM,
                    writer=WRITER,
                    allowlist=_allowlist(config_dir),
                )
            except ValueError as exc:
                raise ServiceAuthUnavailable(str(exc)) from None
            extra: dict[str, Any] = {} if self._clock is None else {"clock": self._clock}
            chain = CheckChain(
                config,
                self._keys,
                audit=lambda row: kit_audit.record_row(config_dir, row),
                revocations=None,
                lang="en",
                **extra,
            )
            self._built = _Built(chain, key)
            return chain


_auth: ServiceAuth | None = None
_auth_lock = threading.Lock()


def use(auth: ServiceAuth | None) -> None:
    """Use this checker from now on (the tests); None builds one from the settings."""
    global _auth  # noqa: PLW0603
    with _auth_lock:
        _auth = auth


def _current(settings: Settings) -> ServiceAuth:
    global _auth  # noqa: PLW0603
    with _auth_lock:
        if _auth is None:
            _auth = ServiceAuth(settings)
        return _auth


async def verify(
    request: Request,
    settings: Settings,
    *,
    catalog_id: str,
    operation: str,
    effect: Effect,
    identity_kinds: frozenset[IdentityKind],
) -> Principal:
    """The verified caller of one operation, or a 401/403/503 in the shape of the API."""
    token = bearer_token(request.headers.get("authorization"))
    if token is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("The request carries no credential of a service."),
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        chain = _current(settings).chain()
    except ServiceAuthUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    wanted = AuthzRequest(
        catalog_id=catalog_id,
        operation=operation,
        effect=effect,
        identity_kinds=identity_kinds,
        correlation_id=request.headers.get(CORRELATION_HEADER),
        no_role_required=True,
        roles=frozenset(),
    )
    try:
        return await anyio.to_thread.run_sync(chain.check, token, wanted)
    except AuthzDenied as exc:
        code = exc.status or status.HTTP_401_UNAUTHORIZED
        log.info("token refused for %s/%s: %s", catalog_id, operation, exc.reason.value)
        raise HTTPException(
            status_code=code,
            detail=_("The credential is not accepted for this operation."),
            headers={"WWW-Authenticate": "Bearer"} if code == 401 else None,
        ) from None
    except httpx.HTTPError:
        raise HTTPException(
            status_code=503, detail=_("The realm keys cannot be fetched.")
        ) from None

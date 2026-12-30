"""Application settings loaded from environment variables via pydantic-settings."""
from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import Field, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*")
INVENTORY_MODULES = ("studio", "flow", "data", "assist")
_HOST_PORT = re.compile(r"\A[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?\Z")


def parse_inventory_sources(value: str) -> dict[str, str]:
    """`INVENTORY_SOURCES` as {module: base URL}; raises ValueError naming what is wrong.

    Only the four modules with work objects, each once, each an https origin without user,
    path, query or fragment: the path `/internal/inventory` is added by the caller.
    """
    found: dict[str, str] = {}
    for part in (p.strip() for p in value.split(",")):
        if not part:
            continue
        module, sep, url = part.partition("=")
        module, url = module.strip(), url.strip()
        if not sep or module not in INVENTORY_MODULES:
            raise ValueError("INVENTORY_SOURCES: each entry is <studio|flow|data|assist>=<url>")
        if module in found:
            raise ValueError(f"INVENTORY_SOURCES: {module} is named twice")
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not _HOST_PORT.match(parts.netloc)
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
            or parts.port == 0
        ):
            raise ValueError(f"INVENTORY_SOURCES: {module} needs an https origin, nothing more")
        found[module] = f"https://{parts.netloc}"
    return dict(sorted(found.items()))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # OIDC endpoints
    oidc_issuer_kc_auth: str
    oidc_issuer_kc_token: str
    oidc_issuer_kc_certs: str
    oidc_role_claim: str = "roles"
    auth_provider: str = "internal_keycloak"

    # Manager application
    # Realm role granting full access (add-ons, catalogs, jobs and dashboard).
    manager_admin_role: str = "manager-admin"
    # Realm role granting dashboard-only access. Admins implicitly have it too.
    manager_user_role: str = "user"
    # Realm role that may manage the accounts and roles of the realm (the Users page). It is
    # not the admin role: the manager calls Keycloak's Admin API with the token of the
    # signed-in user, so this role is also the one that has to carry Keycloak's own
    # user-administration rights (`realm-management`: manage-users and friends).
    manager_identity_admin_role: str = "papaia-admin"
    # Realm role of the auditors: the only role that sees the inventory of work objects
    # ("Bestand", governance GV-21). It is not part of the admin role: like the user role it
    # signs in and reaches the surfaces of every user (overview, account, personal settings,
    # widgets, kit specimen), and on top of them the inventory; no administration page.
    manager_auditor_role: str = "papaia-auditor"
    # Realm role of the second person who confirms a request for information or erasure of a
    # person without an account (page "Data subject requests"). papaia-audit accepts it and
    # the platform's administration role (`MANAGER_IDENTITY_ADMIN_ROLE`); like the auditors'
    # role it signs in and reaches the surfaces of every user, plus that page, and no
    # administration page.
    manager_confirm_role: str = "papaia-confirm"
    manager_host: str
    manager_oidc_client_id: str = "papaia-manager"
    manager_oidc_client_secret: str
    manager_session_secret: str

    # Paths (must equal host paths when running in Docker)
    papaia_config_dir: str
    papaia_workspace_dir: str

    # Where this process reaches the Qdrant of the core's `rag` profile. The service name
    # resolves on the network the manager shares with it. It is the manager's own view:
    # the connection store, which the ingester reads, always holds the address the
    # ingester uses, and this replaces it only when the manager connects (see
    # app/core/vectordb/service.py). The api-key is not a setting: it is read from the
    # RAG module's `.env` at request time, next to the collection and role names (see
    # app/core/rag.py), so a shell on the host and the manager agree on it.
    qdrant_url: str = "http://qdrant:6333"

    # Where this process reaches the ingester's REST control plane, on the same network.
    # The static bearer token (`QI_API_TOKEN`) is read from the RAG module's `.env` at
    # request time like the other secrets (see app/core/rag.py). Not the public URL of the
    # ingester's web interface, which is the browser's address for the sign-in.
    qdrant_ingest_url: str = "http://qdrant-ingest:8300"

    # Where this process reaches the admin API of the core's knowledge-map server, on the same
    # network. Its bearer (`KM_ADMIN_TOKEN`) is read from the module's `.env` at request time
    # (see app/core/knowledge_map.py). The server publishes no port; there is no browser URL.
    knowledge_map_url: str = "http://knowledge-map-mcp:8200"

    # Where this process reaches LiteLLM's HTTP API, on the same network. The Models page reads
    # the served models and their usage from it; it never writes. The master key is not a
    # setting: it is read from `ai/litellm/.env` at request time like the other module secrets
    # (see app/core/litellm.py). Not the public URL of LiteLLM's Admin UI, which is the
    # browser's address for the link on that page.
    litellm_url: str = "http://litellm:4000"

    # Which model gateway the stack runs (`litellm` or `agentgateway`). The stack's root `.env`
    # says so and wins; this is only read when it does not (see app/core/gateway.py).
    papaia_model_gateway: str = ""

    # agentgateway: its manager listener with the read key for it, and the address the active
    # gateway takes model calls on. The listener serves the models, the state of the gateway
    # and the analytics of its request log, nothing else (see app/core/agentgateway.py).
    agentgateway_admin_url: str = "http://agentgateway:15001"
    agentgateway_manager_read_key: str = Field(default="", max_length=512, repr=False)
    papaia_model_gateway_url: str = "http://model-gateway:4000"

    # The search server of the RAG system (qdrant-mcp-rbac) and the audience its tokens carry.
    # The search test and the gold-set runs call its tools with the signed-in person's token,
    # exchanged for this audience, so the person's grants apply as in the chat.
    rag_search_url: str = Field(
        default="http://qdrant-mcp:8000/mcp", min_length=1, max_length=2048
    )
    rag_search_audience: str = Field(default="mcp-qdrant", min_length=1, max_length=128)

    # The manager's own key for LiteLLM (a module key, never the master key) and the model
    # alias it asks. The tuning wizard of a job uses them to propose test questions and to
    # explain its result; without a key the wizard works without both.
    manager_model_key: str = Field(default="", max_length=512, repr=False)
    manager_model_alias: str = Field(default="papaia-chat-fast", min_length=1, max_length=128)

    # The Embedding page's upload area. An upload lives in a staging folder of its own that
    # is removed after a successful run; one that is left (a failed run, a forgotten upload)
    # is removed after this many hours. The sizes are per file and per upload, in MiB; the
    # ingester skips a file larger than its own `QI_MAX_FILE_BYTES` (200 MiB by default).
    ingest_upload_ttl_hours: int = Field(default=24, ge=1, le=720)
    ingest_max_upload_mb: int = Field(default=200, ge=1, le=10_240)
    ingest_max_batch_mb: int = Field(default=2_048, ge=1, le=102_400)

    # The operation `rag.uploads/put_document@1` (app/core/ingest/service_uploads.py): the
    # audience the tokens of its callers carry, the largest document in MiB, and the file
    # types it accepts (extensions, comma-separated; only types it can recognise by content).
    # Who may call it is the azp allow list the core writes for the audience
    # (`security/manager-api/azp-allowlist.json`) and, per job, the clients an administrator
    # approved on the job's overview.
    manager_api_audience: str = Field(
        default="papaia-manager-api", min_length=1, max_length=67
    )
    rag_service_upload_max_mb: int = Field(default=25, ge=1, le=512)
    rag_service_upload_types: str = Field(
        default="pdf,docx,xlsx,pptx,odt,ods,odp,rtf,txt,md,html,csv", max_length=512
    )

    # The interface language for an account that has not chosen one and whose browser asks for
    # none that is shipped (a directory under app/locale, or `en`). A value that names no
    # shipped language is the same as `en`.
    manager_default_locale: str = "en"

    # Where the Modules page takes a module's add-on files from: the repository address of a
    # module, `{name}` standing for its name. The tag and the commit come from the suite's
    # signed bill of materials, never from here. Only https; an installation that cannot reach
    # GitHub points this at its own mirror of the module repositories.
    module_source_url: str = Field(
        default="https://github.com/Fidonis/{name}.git", min_length=10, max_length=2048
    )

    # Where this process reaches the platform's preference service `prefs` (core profile
    # `me`, on the network the manager shares with it). It is asked only while the platform
    # catalog lists Mein Bereich; it then is the one source of the language and the
    # appearance (app/core/prefs.py). No credential: every call carries the signed-in
    # person's own token, exchanged for the audience `papaia-prefs`.
    prefs_url: str = Field(default="http://prefs:8080", min_length=1, max_length=2048)
    # The domain the shared cookies `pk_ui` and `pk_sidebar` are set for after a change, so the
    # other modules below it see the change on their next page (for example
    # `papaia.example.org`). Empty: cookies for the manager's own host only.
    prefs_cookie_domain: str | None = Field(default=None, max_length=253)

    # Where this process reaches the core's `papaia-memory` (core profile `memory`, on the
    # network the manager shares with it): the pages under "Memory" edit the entries of the
    # company and of teams there. No credential: every call carries the signed-in person's own
    # token, exchanged for the audience `papaia-memory` (app/core/shared_memory.py).
    memory_url: str = Field(
        default="http://papaia-memory:8080", min_length=1, max_length=2048
    )

    # TLS (optional — path to custom CA bundle)
    ssl_cert_file: str | None = None

    # papaia.audit/1 rows (governance GV-01). Every write is recorded in a SQLite outbox
    # (default `$PAPAIA_CONFIG_DIR/manager/audit/outbox.sqlite3`) and delivered to the core's
    # `papaia-audit` over mutual TLS with a client certificate of the platform PKI. Without
    # the three files the rows stay in the outbox until they are mounted. Only https.
    audit_outbox_path: str | None = Field(default=None, max_length=4096)
    audit_ingest_url: str = Field(
        default="https://papaia-audit:8443/v1/ingest", min_length=1, max_length=2048
    )
    audit_tls_ca_file: str = Field(default="/run/papaia/audit-tls/ca.pem", max_length=4096)
    audit_tls_cert_file: str = Field(
        default="/run/papaia/audit-tls/client.pem", max_length=4096
    )
    audit_tls_key_file: str = Field(default="/run/papaia/audit-tls/client.key", max_length=4096)
    # The read API of papaia-audit (same service and certificate as above): the page "Data
    # subject requests" lists and decides the requests for information and erasure there, and
    # the page "Permission report" has the report built there (`POST
    # /v1/access-reports/build`), both with the signed-in person's token. Base URL without a
    # path; only https.
    audit_read_url: str = Field(
        default="https://papaia-audit:8443", min_length=1, max_length=2048
    )

    # The connection registry papaia Connect (core profile `connect`), base URL without a path;
    # only https. The ingest pages list and add the accounts the ingester owns there
    # (app/core/connect_registry.py), with the signed-in person's token exchanged for the
    # audience `papaia-connect`. Asked only while the platform catalog lists `connect` and the
    # three files below are there: the CA of the registry's certificate and a client
    # certificate of the CA the registry accepts. They are not the files of papaia-audit
    # above, whose CA is a separate one on purpose, and those never stand in for them.
    connect_url: str = Field(default="https://connect:8080", min_length=1, max_length=2048)
    connect_tls_ca_file: str = Field(default="", max_length=4096)
    connect_tls_cert_file: str = Field(default="", max_length=4096)
    connect_tls_key_file: str = Field(default="", max_length=4096)

    # The inventory of work objects (governance GV-17): where this process reaches each
    # module's `GET /internal/inventory`, as `module=https://host:port` pairs separated by
    # commas (modules: studio, flow, data, assist). The call uses the client certificate of
    # the platform PKI configured above for papaia-audit (mutual TLS). An installed module
    # without an address is listed as not reachable, never left out.
    inventory_sources: str = Field(default="", max_length=4096)

    # Logging
    log_level: str = "INFO"

    @field_validator("manager_host")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @field_validator("audit_ingest_url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("AUDIT_INGEST_URL must be an https URL")
        return v

    @field_validator("audit_read_url")
    @classmethod
    def _https_base(cls, v: str) -> str:
        parts = urlsplit(v)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or "@" in parts.netloc
            or parts.path.strip("/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError("AUDIT_READ_URL must be https://host[:port] without a path")
        return v.rstrip("/")

    @field_validator("connect_url")
    @classmethod
    def _connect_base(cls, v: str) -> str:
        parts = urlsplit(v)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or "@" in parts.netloc
            or parts.path.strip("/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError("CONNECT_URL must be https://host[:port] without a path")
        return v.rstrip("/")

    @field_validator("rag_search_url")
    @classmethod
    def _search_url(cls, v: str) -> str:
        parts = urlsplit(v)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or "@" in parts.netloc
            or parts.query
            or parts.fragment
        ):
            raise ValueError("RAG_SEARCH_URL must be an http(s) URL without credentials")
        return v

    @field_validator("prefs_url", "memory_url")
    @classmethod
    def _http_base(cls, v: str, info: ValidationInfo) -> str:
        parts = urlsplit(v)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or "@" in parts.netloc
            or parts.query
            or parts.fragment
        ):
            name = str(info.field_name).upper()
            raise ValueError(f"{name} must be http(s)://host[:port] without credentials")
        return v.rstrip("/")

    @field_validator("prefs_cookie_domain")
    @classmethod
    def _cookie_domain(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        if not _DOMAIN.fullmatch(v):
            raise ValueError("PREFS_COOKIE_DOMAIN must be a lower-case host name")
        return v

    @field_validator("audit_outbox_path")
    @classmethod
    def _absolute_outbox(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("/"):
            raise ValueError("AUDIT_OUTBOX_PATH must be an absolute path")
        return v

    @field_validator("inventory_sources")
    @classmethod
    def _inventory_sources(cls, v: str) -> str:
        parse_inventory_sources(v)
        return v

    @property
    def inventory_source_map(self) -> dict[str, str]:
        return parse_inventory_sources(self.inventory_sources)

    @property
    def oidc_redirect_uri(self) -> str:
        return f"{self.manager_host}/auth/callback"

    @property
    def is_internal_keycloak(self) -> bool:
        return self.auth_provider == "internal_keycloak"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]

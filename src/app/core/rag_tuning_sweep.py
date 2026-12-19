"""The background task that removes the grants an aborted tuning session left behind.

A tuning session grants the manager's admin role read access on its sandboxes and removes the
grant when a variant is measured or the session is cancelled. A closed browser or a restart of
the manager stops the session half-way, and its grants stay. This task runs `rag_tuning.sweep`
once at start and then every few minutes against the integrated Qdrant, the only one the search
server reads, and records every cancelled session and every removed grant in the audit log.

It does nothing without the RAG profile or while the default connection has no usable key. It
assumes one process, like the scheduler and the embedding clean-up.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from app.config import Settings
from app.core import rag_tuning
from app.core.audit import write_audit_entry
from app.core.ingest.client import IngestClient
from app.core.qdrant import QdrantClient, tls_verify
from app.core.rag import rag_active, rag_backend, rag_secrets
from app.core.rag_collections import CollectionStore
from app.core.vectordb.errors import UnknownConnectionError
from app.core.vectordb.service import DEFAULT_NAME, ConnectionService

log = logging.getLogger(__name__)

INTERVAL = 300.0


async def sweep_once(settings: Settings, *, transport: Any = None) -> rag_tuning.Swept:
    """One pass. Raises for a Qdrant problem; the caller logs it and tries again later."""
    config_dir = settings.papaia_config_dir
    if not rag_active(config_dir):
        return rag_tuning.Swept()
    try:
        connection = ConnectionService(settings).resolve(DEFAULT_NAME)
    except UnknownConnectionError:
        return rag_tuning.Swept()
    if not connection.api_key or connection.key_state == "unreadable":
        return rag_tuning.Swept()
    token = rag_secrets(config_dir).ingest_api_token
    async with (
        QdrantClient(
            connection.url,
            connection.api_key,
            verify=tls_verify(settings.ssl_cert_file),
            transport=transport,
        ) as qdrant,
        IngestClient(settings.qdrant_ingest_url, token, transport=transport) as ingest,
    ):
        store = CollectionStore(qdrant, rag_backend(config_dir), connection=connection.name)

        async def purge(collection: str) -> None:
            await store.delete(collection)

        async def unused(_collection: str) -> None:
            raise RuntimeError("a sweep never grants")

        tools = rag_tuning.Tools(ingest=ingest, grant=unused, purge=purge, search=None)
        swept = await rag_tuning.sweep(
            config_dir,
            tools,
            lambda: store.granted_collections(rag_tuning.SANDBOX_PREFIX),
            store.revoke_grants,
        )
    for job_id in swept.cancelled:
        write_audit_entry(
            config_dir,
            user="manager",
            action="rag.tuning.abandon",
            target=job_id,
            params={"after_seconds": int(rag_tuning.ABANDONED_SECONDS)},
        )
    for collection, reason in swept.revoked:
        write_audit_entry(
            config_dir,
            user="manager",
            action="rag.tuning.grant.remove",
            target=collection,
            params={"reason": reason},
        )
    return swept


class TuningSweeper:
    def __init__(
        self, settings: Settings, *, transport: Any = None, interval: float = INTERVAL
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Begin sweeping. Needs the running event loop, so it is called from the startup hook."""
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="tuning-sweep")

    def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._stopping, self._task = self._task, None

    async def stopped(self) -> None:
        """Wait until a cancelled task is gone (used by the tests)."""
        task = self._stopping
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._stopping = None

    async def _run(self) -> None:
        while True:
            try:
                swept = await sweep_once(self._settings, transport=self._transport)
                if swept.cancelled or swept.revoked:
                    log.info(
                        "tuning clean-up: %d session(s) cancelled, %d grant(s) removed",
                        len(swept.cancelled),
                        len(swept.revoked),
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                # A failed pass costs the clean-up of this round, never the manager.
                log.exception("the tuning clean-up failed; it will be tried again")
            await asyncio.sleep(self._interval)

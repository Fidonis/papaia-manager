"""The usage LiteLLM recorded, as CSV: what is gone once its data is deleted.

agentgateway takes over no history, so this is read from LiteLLM itself, whichever gateway
is active. A file is complete or there is none: a window LiteLLM cannot hand out in full is
read in halves."""
from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from typing import Any

import httpx

from app.config import Settings
from app.core.audit import csv_safe
from app.core.gateway import LITELLM, ZERO, Metrics, title
from app.core.litellm import (
    NO_KEY,
    LitellmClient,
    LitellmRejected,
    LitellmUnavailable,
    litellm_secrets,
)
from app.core.model_usage import MAX_DAYS, Window, metrics_from, parse_usage, utc_today
from app.core.qdrant import tls_verify
from app.i18n import N_

# Before any installation had LiteLLM.
FIRST_DAY = date(2023, 1, 1)
INCOMPLETE = N_("%(title)s has more rows for %(day)s than can be read, so nothing was exported.")
COLUMNS = (
    "date",
    "model",
    "requests",
    "failed_requests",
    "prompt_tokens",
    "completion_tokens",
    "spend",
)

_Row = tuple[str, str, int, int, int, int, float]


async def _rows(client: LitellmClient, start: date, end: date) -> list[_Row]:
    results, complete = await client.daily_activity(start, end)
    if not complete:
        if start == end:
            raise LitellmRejected(INCOMPLETE, {"title": title(LITELLM), "day": start.isoformat()})
        middle = start + (end - start) // 2
        return await _rows(client, start, middle) + await _rows(
            client, middle + timedelta(days=1), end
        )
    usage = parse_usage(results, Window("custom", start, end))
    rest = _without_group(results, usage, start, end)
    return rest + [
        (
            day.isoformat(),
            model,
            metrics.requests,
            metrics.failed,
            metrics.prompt_tokens,
            metrics.completion_tokens,
            metrics.spend,
        )
        for model, days in usage.items()
        for day, metrics in days.items()
    ]


def _without_group(
    results: list[dict[str, Any]],
    usage: dict[str, dict[date, Metrics]],
    start: date,
    end: date,
) -> list[_Row]:
    """What a day's total holds beyond its model groups: LiteLLM counts a request without a
    model group into the day only. One row per such day, with an empty model."""
    totals: dict[date, Metrics] = {}
    for entry in results:
        try:
            day = date.fromisoformat(str(entry.get("date")))
        except ValueError:
            continue
        if start <= day <= end:
            totals[day] = totals.get(day, ZERO) + metrics_from(entry.get("metrics"))
    rows: list[_Row] = []
    for day, total in totals.items():
        named = sum((days.get(day, ZERO) for days in usage.values()), ZERO)
        counts = (
            max(total.requests - named.requests, 0),
            max(total.failed - named.failed, 0),
            max(total.prompt_tokens - named.prompt_tokens, 0),
            max(total.completion_tokens - named.completion_tokens, 0),
        )
        # Rounded: adding up floats leaves a remainder of its own.
        spend = max(round(total.spend - named.spend, 9), 0.0)
        if any(counts) or spend:
            rows.append((day.isoformat(), "", *counts, spend))
    return rows


async def litellm_usage_csv(
    settings: Settings, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[str, str]:
    """The file's name and content: one row per UTC day and model, oldest first. Raises
    `GatewayError`."""
    secrets = litellm_secrets(settings.papaia_config_dir)
    if not secrets.master_key:
        raise LitellmUnavailable(NO_KEY)
    rows: list[_Row] = []
    async with LitellmClient(
        settings.litellm_url,
        secrets.master_key,
        verify=tls_verify(settings.ssl_cert_file),
        transport=transport,
    ) as client:
        start, today = FIRST_DAY, utc_today()
        while start <= today:
            end = min(start + timedelta(days=MAX_DAYS - 1), today)
            rows += await _rows(client, start, end)
            start = end + timedelta(days=1)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for day, model, *numbers in sorted(rows):
        writer.writerow([day, csv_safe(str(model)), *numbers])
    return f"litellm-usage-{today.isoformat()}.csv", out.getvalue()

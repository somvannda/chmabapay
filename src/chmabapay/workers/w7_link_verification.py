"""W7 LinkVerificationWorker — the slow second look at a stored ABA PayWay link.

A link is verified exactly once, where it is written. If PayWay was unreachable at
that moment the link is stored `unverified` and the store stays `draft` ("active" is a
claim about a destination we never confirmed) — while still taking payments. Until
2026-12 nothing looked again, so a perfectly good destination could sit behind a draft
badge for good, and the merchant had to re-save a link they had already given us.

This worker is the pass that does not need them to. It re-probes links that are still
unconfirmed, oldest first, one bounded batch at a time (`LINK_REVERIFY_BATCH_SIZE`), and
promotes a store when PayWay confirms. It never demotes: a store that already takes
payments is not taken offline because a check failed, which is the same rule
`services.stores.verify_links` follows.

Hourly by default (`LINK_REVERIFY_INTERVAL_SECONDS`), deduped per hour through the
transport so several replicas do not each sweep.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from ..config import get_settings
from ..db import session_factory
from ..services import stores as store_svc
from .base import Worker
from .job import Job

log = logging.getLogger(__name__)

QUEUE = "stores.link_verification"


def _now() -> datetime:
    return datetime.now(UTC)


def link_reverify_heartbeat_dedup_key(now: datetime | None = None) -> str:
    """One sweep per hour, enforced by the transport rather than a per-process timer —
    with `redis` there may be several worker processes, and each would otherwise sweep."""
    t = now or _now()
    return f"links:{t:%Y-%m-%dT%H}"


def link_reverify_heartbeat_job_payload(limit: int | None = None) -> dict[str, Any]:
    settings = get_settings()
    batch = limit if limit is not None else (settings.link_reverify_batch_size or 25)
    return {"limit": int(batch), "heartbeat_at": _now().isoformat()}


class LinkVerificationWorker(Worker):
    prefetch = 1
    concurrency = 1

    queue_name = QUEUE

    async def process(self, job: Job) -> dict[str, Any]:
        limit = int(
            job.payload.get("limit") or get_settings().link_reverify_batch_size or 25
        )
        async with session_factory() as session:
            summary = await store_svc.reverify_unconfirmed_links(session, limit=limit)
        if any(summary.values()):
            log.info("W7 link re-check: %s", summary)
        return {"ok": True, "limit": limit, **summary}

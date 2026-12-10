"""Attaching a payment destination to a store.

A store's link is where its money goes. It used to be written with no check and
stamped `verified`, so a mistyped slug produced a store that read "active" and
failed at the merchant's first customer. These tests cover the three answers PayWay
can give, and what each one is allowed to do to a store.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest_asyncio
from conftest import make_account, make_key
from sqlalchemy import select

from chmabapay import models
from chmabapay.db import session_factory
from chmabapay.main import app
from chmabapay.services import payway_parser
from chmabapay.services import stores as store_svc
from chmabapay.workers.job import Job
from chmabapay.workers.w7_link_verification import (
    LinkVerificationWorker,
    link_reverify_heartbeat_dedup_key,
    link_reverify_heartbeat_job_payload,
)


@pytest_asyncio.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        yield c


PAYWAY_LINK = "https://link.payway.com.kh/ABAPAYpe518710Y"


def _slug_of(raw_link: str) -> str:
    """The last path segment, which is the merchant account id PayWay resolves."""
    trimmed = raw_link.split("?")[0].split("#")[0].rstrip("/")
    return trimmed.rsplit("/", 1)[-1] or trimmed


def probe_returning(
    monkeypatch,
    outcome: str,
    *,
    merchant_name: str | None = "Sokha Cafe",
    calls: list[str] | None = None,
):
    """Replace the PayWay link probe with a fixed answer.

    The autouse `_no_live_aba` fixture already keeps this suite off the network with
    an `ok` answer; this is how a test asks for the other two outcomes, which are the
    ones with behaviour attached.
    """

    async def fake(raw_link: str, *, timeout: float = 6.0):
        if calls is not None:
            calls.append(raw_link)
        return payway_parser.PayWayLinkCheck(
            outcome=outcome,
            slug=payway_parser._extract_slug(raw_link),
            merchant_name=merchant_name if outcome == "ok" else None,
            detail=None if outcome == "ok" else "stubbed",
        )

    monkeypatch.setattr(payway_parser, "verify_link", fake)


async def _store_payload(client, raw_link: str, **link_extra):
    account = await make_account()
    raw_key, _ = await make_key(account)
    return (
        account,
        {"Authorization": f"Bearer {raw_key}"},
        {
            "name": "Sokha Cafe",
            "link": {
                "raw_link": raw_link,
                "merchant_account_id": _slug_of(raw_link),
                **link_extra,
            },
        },
    )


async def link_row(store_public_id: str) -> models.PaymentLink:
    async with session_factory() as session:
        store_id = (
            await session.execute(
                select(models.Store.id).where(
                    models.Store.public_id == store_public_id
                )
            )
        ).scalar_one()
        return (
            await session.execute(
                select(models.PaymentLink).where(
                    models.PaymentLink.store_id == store_id
                )
            )
        ).scalar_one()


async def test_a_link_payway_confirms_activates_the_store(client, monkeypatch):
    probe_returning(monkeypatch, "ok", merchant_name="Sokha Cafe")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)

    res = await client.post("/api/v1/stores", json=payload, headers=headers)
    assert res.status_code == 201, res.text
    store = res.json()
    assert store["status"] == "active"
    assert store["link"]["verification"] == models.LINK_VERIFIED
    # The caller left the merchant name blank, so PayWay's own answer fills it in
    # rather than leaving the payer looking at nothing in their banking app.
    assert store["link"]["merchant_name"] == "Sokha Cafe"


async def test_the_callers_merchant_name_wins_over_the_probe(client, monkeypatch):
    """It is what the payer sees, and the merchant knows their outlet."""
    probe_returning(monkeypatch, "ok", merchant_name="PROBED NAME PVT LTD")
    _account, headers, payload = await _store_payload(
        client, PAYWAY_LINK, merchant_name="Sokha Cafe"
    )

    res = await client.post("/api/v1/stores", json=payload, headers=headers)
    assert res.status_code == 201, res.text
    assert res.json()["link"]["merchant_name"] == "Sokha Cafe"


async def test_a_link_payway_does_not_know_is_refused(client, monkeypatch):
    """The typo case, and the reason this check exists at all."""
    probe_returning(monkeypatch, "not_found")
    _account, headers, payload = await _store_payload(
        client, "https://link.payway.com.kh/ABAPAYpe518710X"
    )

    res = await client.post("/api/v1/stores", json=payload, headers=headers)
    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert detail.startswith("payway_link_not_found:")

    # Refused means refused: no store was created to sit there looking active.
    assert (await client.get("/api/v1/stores", headers=headers)).json()["data"] == []


async def test_a_value_that_is_not_a_payway_link_never_reaches_the_probe(
    client, monkeypatch
):
    """A shape check first, so an obvious mistake costs no outbound call."""
    calls: list[str] = []
    probe_returning(monkeypatch, "ok", calls=calls)
    _account, headers, payload = await _store_payload(
        client, "bakong://126071610243081"
    )

    res = await client.post("/api/v1/stores", json=payload, headers=headers)
    assert res.status_code == 400, res.text
    assert res.json()["detail"].startswith("payway_link_invalid:")
    assert calls == []


async def test_a_link_that_is_too_short_to_be_a_slug_is_refused(client, monkeypatch):
    calls: list[str] = []
    probe_returning(monkeypatch, "ok", calls=calls)
    _account, headers, payload = await _store_payload(client, "abc")

    res = await client.post("/api/v1/stores", json=payload, headers=headers)
    assert res.status_code == 400, res.text
    assert res.json()["detail"].startswith("payway_link_invalid:")
    assert calls == []


async def test_payway_being_unreachable_does_not_block_the_merchant(client, monkeypatch):
    """Our inability to check is not the merchant's mistake.

    The link is stored so nothing is lost and the merchant can carry on, but it is
    recorded as unverified and the store stays `draft` — "active" would be a claim
    about a destination we never confirmed. A draft store with a link still accepts
    payments, so this does not stop the integration.
    """
    probe_returning(monkeypatch, "inconclusive")
    _account, headers, payload = await _store_payload(
        client, PAYWAY_LINK, merchant_name="Sokha Cafe"
    )

    res = await client.post("/api/v1/stores", json=payload, headers=headers)
    assert res.status_code == 201, res.text
    store = res.json()
    assert store["status"] == "draft"
    assert store["link"]["verification"] == models.LINK_UNVERIFIED

    created = await client.post(
        "/api/v1/payments",
        json={"amount": 2.0, "store": store["id"], "hosted_qr": False},
        headers=headers,
    )
    assert created.status_code == 201, created.text


async def test_replacing_a_live_stores_link_does_not_downgrade_it(client, monkeypatch):
    """Promotion is one-way here: a failed re-check must not take a store offline."""
    probe_returning(monkeypatch, "ok")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    assert created["status"] == "active"

    probe_returning(monkeypatch, "inconclusive")
    res = await client.put(
        f"/api/v1/stores/{created['id']}/link",
        json={"raw_link": PAYWAY_LINK, "merchant_account_id": "ABAPAYpe518710Y"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "active"
    assert (await link_row(created["id"])).verification == models.LINK_UNVERIFIED


async def test_verify_promotes_a_store_whose_link_was_saved_unconfirmed(
    client, monkeypatch
):
    """The retry that was missing.

    A link written while PayWay was unreachable is stored `unverified` and the store
    stays `draft`. Nothing used to look again, so a good destination could sit behind a
    draft badge for good — while still taking payments. Verifying re-probes the link
    already on the store and is what lifts it.
    """
    probe_returning(monkeypatch, "inconclusive")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    assert created["status"] == "draft"
    assert created["link"]["verification"] == models.LINK_UNVERIFIED

    probe_returning(monkeypatch, "ok")
    res = await client.post(
        f"/api/v1/stores/{created['id']}/link/verify", headers=headers
    )
    assert res.status_code == 200, res.text
    store = res.json()
    assert store["status"] == "active"
    assert store["link"]["verification"] == models.LINK_VERIFIED
    assert (await link_row(created["id"])).verification == models.LINK_VERIFIED


async def test_verify_is_a_no_op_on_a_store_with_no_link(client):
    """Nothing to confirm is not a failure: the store answers itself, still a draft."""
    account = await make_account()
    raw_key, _ = await make_key(account)
    headers = {"Authorization": f"Bearer {raw_key}"}
    created = (
        await client.post(
            "/api/v1/stores", json={"name": "No Destination"}, headers=headers
        )
    ).json()
    assert created["status"] == "draft"

    res = await client.post(
        f"/api/v1/stores/{created['id']}/link/verify", headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "draft"
    assert res.json()["link"] is None


async def test_verify_refuses_a_disabled_store(client, monkeypatch):
    """Verify writes the link's state, so it follows the same rule as every other
    write: a disabled store is left alone until `enable` reverses the decision."""
    probe_returning(monkeypatch, "ok")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    await client.post(f"/api/v1/stores/{created['id']}/disable", headers=headers)

    res = await client.post(
        f"/api/v1/stores/{created['id']}/link/verify", headers=headers
    )
    assert res.status_code == 400, res.text
    assert res.json()["detail"] == "store_disabled"
    assert (await link_row(created["id"])).verification == models.LINK_VERIFIED


async def test_a_refused_verify_leaves_the_stored_link_alone(client, monkeypatch):
    """A slug PayWay no longer knows is refused, and nothing is half-written."""
    probe_returning(monkeypatch, "inconclusive")
    account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    assert created["status"] == "draft"

    probe_returning(monkeypatch, "not_found")
    res = await client.post(
        f"/api/v1/stores/{created['id']}/link/verify", headers=headers
    )
    assert res.status_code == 400, res.text
    assert res.json()["detail"].startswith("payway_link_not_found:")

    row = await link_row(created["id"])
    assert row.verification == models.LINK_UNVERIFIED
    assert row.raw_link == PAYWAY_LINK


async def test_verify_does_not_take_a_live_store_offline(client, monkeypatch):
    """A failed re-check is our problem, not a reason to stop selling."""
    probe_returning(monkeypatch, "ok")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    assert created["status"] == "active"

    probe_returning(monkeypatch, "inconclusive")
    res = await client.post(
        f"/api/v1/stores/{created['id']}/link/verify", headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "active"
    # The latest answer is recorded, because that is what a probe result is — but the
    # store keeps taking payments.
    assert res.json()["link"]["verification"] == models.LINK_UNVERIFIED


# --------------------------------------------------------------------------- #
# Removing a destination
# --------------------------------------------------------------------------- #
async def _link_currencies(store_public_id: str) -> list[str]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(models.PaymentLink.currency)
                .join(models.Store, models.Store.id == models.PaymentLink.store_id)
                .where(models.Store.public_id == store_public_id)
                .order_by(models.PaymentLink.id)
            )
        ).scalars().all()
    return list(rows)


async def _dual_store(client, monkeypatch) -> tuple[dict, dict[str, str]]:
    """A store holding a dollars link and a riel one, both confirmed."""

    async def fake(raw_link: str, *, timeout: float = 6.0):
        # The riel slug reports KHR, the way the conftest stub does: PayWay's own answer
        # is what lets a KHR destination pass the fail-closed currency check.
        slug = payway_parser._extract_slug(raw_link)
        return payway_parser.PayWayLinkCheck(
            outcome="ok",
            slug=slug,
            merchant_name="Dual Merchant",
            currency="KHR" if "khr" in (slug or "").lower() else None,
        )

    monkeypatch.setattr(payway_parser, "verify_link", fake)
    account = await make_account(email="dual@chmaba.test", name="Dual Merchant")
    raw_key, _ = await make_key(account)
    headers = {"Authorization": f"Bearer {raw_key}"}
    res = await client.post(
        "/api/v1/stores",
        json={
            "name": "Dual Store",
            "links": [
                {
                    "raw_link": "https://link.payway.com.kh/dual-usd",
                    "merchant_account_id": "dual-usd",
                    "currency": "USD",
                },
                {
                    "raw_link": "https://link.payway.com.kh/dual-khr",
                    "merchant_account_id": "dual-khr",
                    "currency": "KHR",
                },
            ],
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    return res.json(), headers


async def test_removing_the_last_link_drops_the_store_to_draft(client, monkeypatch):
    """`active` is a claim that a destination exists; with none, the claim is false.

    This is the other half of the draft story: a merchant who takes a wrong destination
    out should not be left reading "active" on a store that cannot mint a code.
    """
    probe_returning(monkeypatch, "ok")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    assert created["status"] == "active"

    res = await client.delete(f"/api/v1/stores/{created['id']}/link", headers=headers)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "draft"
    assert res.json()["link"] is None
    assert await _link_currencies(created["id"]) == []

    # And it is a real refusal downstream: no destination, no code.
    payment = await client.post(
        "/api/v1/payments",
        json={"amount": 1.0, "store": created["id"], "hosted_qr": False},
        headers=headers,
    )
    assert payment.status_code == 400, payment.text
    assert payment.json()["detail"] == "payment_link_disabled"


async def test_removing_one_currency_leaves_the_other_and_stays_active(
    client, monkeypatch
):
    """A dual-currency store that drops riel is still a live dollar store."""
    store, headers = await _dual_store(client, monkeypatch)
    assert store["status"] == "active"
    assert sorted(await _link_currencies(store["id"])) == ["KHR", "USD"]

    res = await client.delete(
        f"/api/v1/stores/{store['id']}/link?currency=KHR", headers=headers
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "active"
    assert await _link_currencies(store["id"]) == ["USD"]
    assert res.json()["link"]["currency"] == "USD"


async def test_removing_a_currency_from_a_two_link_store_needs_the_currency(
    client, monkeypatch
):
    """Two destinations and no currency named: the API refuses rather than guessing
    which payout destination to take away."""
    store, headers = await _dual_store(client, monkeypatch)

    res = await client.delete(f"/api/v1/stores/{store['id']}/link", headers=headers)
    assert res.status_code == 400, res.text
    assert res.json()["detail"].startswith("link_currency_required:")
    assert sorted(await _link_currencies(store["id"])) == ["KHR", "USD"]


async def test_removing_a_currency_the_store_does_not_hold_is_a_404(
    client, monkeypatch
):
    probe_returning(monkeypatch, "ok")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()

    res = await client.delete(
        f"/api/v1/stores/{created['id']}/link?currency=KHR", headers=headers
    )
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == "link_not_found"
    assert await _link_currencies(created["id"]) == ["USD"]


async def test_removing_a_link_from_a_disabled_store_is_refused(client, monkeypatch):
    probe_returning(monkeypatch, "ok")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    await client.post(f"/api/v1/stores/{created['id']}/disable", headers=headers)

    res = await client.delete(f"/api/v1/stores/{created['id']}/link", headers=headers)
    assert res.status_code == 400, res.text
    assert res.json()["detail"] == "store_disabled"
    assert await _link_currencies(created["id"]) == ["USD"]


# --------------------------------------------------------------------------- #
# The sweep that does not need the merchant to press anything
# --------------------------------------------------------------------------- #
async def _store_status(public_id: str) -> str:
    async with session_factory() as session:
        return (
            await session.execute(
                select(models.Store.status).where(models.Store.public_id == public_id)
            )
        ).scalar_one()


async def test_the_sweep_lifts_a_draft_whose_link_payway_now_answers_for(
    client, monkeypatch
):
    """A store created while ABA was down goes live on its own, eventually.

    This is the whole point of the sweep: the retry button exists, but nobody should
    have to know to press it — least of all a merchant who gave us a valid link and was
    told nothing was wrong with it.
    """
    probe_returning(monkeypatch, "inconclusive")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    assert created["status"] == "draft"

    probe_returning(monkeypatch, "ok")
    async with session_factory() as session:
        summary = await store_svc.reverify_unconfirmed_links(session)

    assert summary == {"checked": 1, "promoted": 1, "refused": 0, "failed": 0}
    assert await _store_status(created["id"]) == "active"
    assert (await link_row(created["id"])).verification == models.LINK_VERIFIED
    # Nobody pressed anything, so the row names the platform rather than a person.
    async with session_factory() as session:
        entry = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "store.link_verified"
                )
            )
        ).scalar_one()
    assert entry.actor_account_id is None


async def test_the_sweep_is_bounded_by_its_batch(client, monkeypatch):
    """One sweep is a fixed amount of outbound ABA traffic, whatever the backlog.

    The backlog is the thing an outage creates, so an unbounded pass would answer an
    ABA outage with a burst of calls to ABA.
    """
    probe_returning(monkeypatch, "inconclusive")
    created = []
    for index in range(2):
        account = await make_account(
            email=f"sweep{index}@chmaba.test", name=f"Sweep {index}"
        )
        raw_key, _ = await make_key(account)
        headers = {"Authorization": f"Bearer {raw_key}"}
        created.append(
            (
                await client.post(
                    "/api/v1/stores",
                    json={
                        "name": f"Sweep store {index}",
                        "link": {
                            "raw_link": f"https://link.payway.com.kh/ABAPAYsweep{index}000",
                            "merchant_account_id": f"ABAPAYsweep{index}000",
                        },
                    },
                    headers=headers,
                )
            ).json()
        )

    probe_returning(monkeypatch, "ok")
    async with session_factory() as session:
        summary = await store_svc.reverify_unconfirmed_links(session, limit=1)

    assert summary == {"checked": 1, "promoted": 1, "refused": 0, "failed": 0}
    statuses = [await _store_status(store["id"]) for store in created]
    assert sorted(statuses) == ["active", "draft"]


async def test_the_sweep_only_probes_links_that_are_unconfirmed(client, monkeypatch):
    """A confirmed link costs no outbound call and no audit row.

    The sweep is unbounded in time, so what it must never do is re-probe the whole book
    every hour: an ABA outage would become our poll loop.
    """
    calls: list[str] = []
    probe_returning(monkeypatch, "ok", calls=calls)
    _a, confirmed_headers, confirmed_payload = await _store_payload(
        client, "https://link.payway.com.kh/ABAPAYconfirmed00"
    )
    confirmed = (
        await client.post(
            "/api/v1/stores", json=confirmed_payload, headers=confirmed_headers
        )
    ).json()
    assert confirmed["status"] == "active"

    probe_returning(monkeypatch, "inconclusive")
    # A second account, because `_store_payload` always makes the same merchant.
    other = await make_account(email="second@chmaba.test", name="Second")
    raw_key, _ = await make_key(other)
    draft_headers = {"Authorization": f"Bearer {raw_key}"}
    draft = (
        await client.post(
            "/api/v1/stores",
            json={
                "name": "Second Store",
                "link": {
                    "raw_link": "https://link.payway.com.kh/ABAPAYunconfirmed0",
                    "merchant_account_id": "ABAPAYunconfirmed0",
                },
            },
            headers=draft_headers,
        )
    ).json()
    assert draft["status"] == "draft"

    calls.clear()
    probe_returning(monkeypatch, "ok", calls=calls)
    async with session_factory() as session:
        summary = await store_svc.reverify_unconfirmed_links(session)

    assert [call for call in calls] == ["https://link.payway.com.kh/ABAPAYunconfirmed0"]
    assert summary["checked"] == 1
    assert summary["promoted"] == 1
    # The confirmed store's row is untouched, so there is no second audit entry for it.
    async with session_factory() as session:
        actions = (
            (
                await session.execute(
                    select(models.AuditLog.action).where(
                        models.AuditLog.action == "store.link_verified"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert list(actions) == ["store.link_verified"]


async def test_the_sweep_survives_a_link_payway_no_longer_knows(client, monkeypatch):
    """One dead link must not stop the pass, and must not be rewritten into anything."""
    probe_returning(monkeypatch, "inconclusive")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()

    probe_returning(monkeypatch, "not_found")
    async with session_factory() as session:
        summary = await store_svc.reverify_unconfirmed_links(session)

    assert summary == {"checked": 0, "promoted": 0, "refused": 1, "failed": 0}
    assert await _store_status(created["id"]) == "draft"
    assert (await link_row(created["id"])).raw_link == PAYWAY_LINK


async def test_the_sweep_leaves_a_disabled_store_alone(client, monkeypatch):
    """Verification writes, so it follows the same rule as every other write here."""
    probe_returning(monkeypatch, "inconclusive")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()
    await client.post(f"/api/v1/stores/{created['id']}/disable", headers=headers)

    calls: list[str] = []
    probe_returning(monkeypatch, "ok", calls=calls)
    async with session_factory() as session:
        summary = await store_svc.reverify_unconfirmed_links(session)

    assert summary == {"checked": 0, "promoted": 0, "refused": 0, "failed": 0}
    assert calls == []
    assert await _store_status(created["id"]) == "disabled"


async def test_the_worker_runs_the_sweep_from_its_heartbeat(client, monkeypatch):
    """The heartbeat payload is the only thing the worker needs: no ids, no batches."""
    probe_returning(monkeypatch, "inconclusive")
    _account, headers, payload = await _store_payload(client, PAYWAY_LINK)
    created = (await client.post("/api/v1/stores", json=payload, headers=headers)).json()

    probe_returning(monkeypatch, "ok")
    worker = LinkVerificationWorker()
    result = await worker.process(
        Job(
            queue_name=LinkVerificationWorker.queue_name,
            payload=link_reverify_heartbeat_job_payload(),
        )
    )

    assert result["ok"] is True
    assert result["promoted"] == 1
    assert await _store_status(created["id"]) == "active"


def test_the_heartbeat_dedup_key_changes_hourly():
    """One sweep per hour, whichever process asks: the transport does the dedup."""
    first = datetime(2026, 12, 10, 9, 5, tzinfo=UTC)
    same_hour = datetime(2026, 12, 10, 9, 55, tzinfo=UTC)
    next_hour = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)

    assert link_reverify_heartbeat_dedup_key(first) == link_reverify_heartbeat_dedup_key(
        same_hour
    )
    assert link_reverify_heartbeat_dedup_key(first) != link_reverify_heartbeat_dedup_key(
        next_hour
    )

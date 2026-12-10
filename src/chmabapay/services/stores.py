"""Store (merchant) provisioning and payment-link management.

Auditing here follows one rule: **any change to where a store's money is sent
writes a `store.link_set` row.** A store created with a link, a link attached to
an existing store and a link replaced by a PATCH all produce it, because "who
pointed this store's payouts at that account" is the question an audit trail
exists to answer. The generic `store.created` / `store.updated` / `store.disabled`
rows describe the rest of the mutation.
"""

from __future__ import annotations

import logging
import re
from typing import Literal, NamedTuple, cast

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import audit, models
from ..config import get_settings
from ..schemas import LinkCreate, LinkIn, StoreCreate, StorePatch, normalize_currency
from . import payway_parser
from .payments import gen_public_id

log = logging.getLogger(__name__)


def _link_details(payload: LinkIn | LinkCreate) -> dict:
    # Both link schemas reach here: `LinkIn` from the dedicated attach route,
    # `LinkCreate` nested inside StoreCreate/StorePatch. They carry the same
    # fields, which is why `attach_link_to_store` accepts either.
    return {
        "merchant_account_id": payload.merchant_account_id,
        "merchant_name": payload.merchant_name,
    }


MAX_LINKS = 2  # the two currencies ABA can settle in


def _links_from(payload: StoreCreate | StorePatch) -> list[LinkCreate]:
    """The destinations a create/update named, with the ambiguous cases refused.

    `link` and `links` are two spellings of the same intent, so sending both is a
    contradiction rather than a merge. Two links in one currency is the other
    contradiction: the schema allows one row per (store, currency), and a request that
    would violate that should fail with a sentence rather than a database error.
    """
    single = getattr(payload, "link", None)
    many = getattr(payload, "links", None)
    if single is not None and many:
        raise HTTPException(
            status_code=400,
            detail="link_and_links: send `link` or `links`, not both.",
        )
    candidates = list(many) if many else ([single] if single is not None else [])
    if len(candidates) > MAX_LINKS:
        raise HTTPException(
            status_code=400,
            detail=f"too_many_links: a store holds at most {MAX_LINKS}, one per currency.",
        )
    seen: set[str] = set()
    for candidate in candidates:
        currency = normalize_currency(candidate.currency)
        if currency in seen:
            raise HTTPException(
                status_code=400,
                detail=f"duplicate_link_currency: two links were sent for {currency}.",
            )
        seen.add(currency)
    return candidates


# A store's destination must be an ABA PayWay share link or the slug of one. This is
# the cheap half of the check — a value that is not a PayWay link at all (a Bakong
# account id, an arbitrary URL) is refused here without spending an outbound call.
PAYWAY_LINK_HOST = "payway.com.kh"
_BARE_SLUG = re.compile(r"[A-Za-z0-9._-]{4,64}")


def _link_shape_error(raw_link: str) -> str | None:
    s = (raw_link or "").strip()
    if not s:
        return "a link is required"
    if "/" in s:
        if PAYWAY_LINK_HOST not in s.lower():
            return (
                "expected an ABA PayWay share link such as "
                "https://link.payway.com.kh/ABAPAYxxxxxxx"
            )
        return None
    if not _BARE_SLUG.fullmatch(s):
        return "expected an ABA PayWay share link, or its slug (4-64 characters)"
    return None


def _enforce_currency_allowed(
    payload: LinkIn | LinkCreate, check: payway_parser.PayWayLinkCheck
) -> None:
    """Refuse a store currency the destination cannot honour.

    Two independent conditions, both fail-closed:

      * KHR is gated behind `enable_khr_currency` — off by default, because the
        feature is new and an ABA PayWay link is single-currency.
      * The requested currency must be *confirmed* to match what PayWay's own page
        reported. A confirmed mismatch is refused; so is an unreadable currency for
        anything other than the USD default. The SSR payload does not always carry
        the currency, and "we could not tell" must never quietly become "trust the
        merchant's choice" — that is how a KHR store ends up pointed at a USD link
        and every payment fails reconciliation.
    """
    requested = normalize_currency(getattr(payload, "currency", None))
    if requested == "KHR" and not get_settings().enable_khr_currency:
        raise HTTPException(
            status_code=400,
            detail=(
                "khr_currency_disabled: KHR stores are not switched on for this "
                "deployment yet."
            ),
        )

    link_currency = normalize_currency(check.currency) if check.currency else None
    if link_currency is not None and link_currency != requested:
        raise HTTPException(
            status_code=400,
            detail=(
                f"payway_link_currency_mismatch: this ABA PayWay link settles in "
                f"{link_currency}, but the store was set to {requested}."
            ),
        )
    if link_currency is None and requested != "USD":
        raise HTTPException(
            status_code=400,
            detail=(
                "payway_link_currency_unverified: PayWay did not report this "
                f"link's currency, so a {requested} store cannot be confirmed "
                "against it. Use a link PayWay reports the currency for."
            ),
        )


async def resolve_link(payload: LinkIn | LinkCreate) -> str:
    """Settle a link's verification against PayWay, or refuse it. Returns the state.

    A store used to be marked ``verified`` and ``active`` on write with no check at
    all, so a mistyped slug produced a store that looked ready and failed on the
    merchant's first customer as a 502. Two things are checked now:

      - the shape, which needs no network and catches a value that is not a PayWay
        link in the first place;
      - PayWay's own answer for the slug, which is the only thing that can catch a
        typo, because a mistyped slug is still a well-formed string.

    Only a positive answer marks the link verified. When PayWay cannot be reached the
    link is stored as *unverified*: an ABA outage must not block a signup, and an
    unverified store still takes payments.
    """
    raw = (payload.raw_link or "").strip()
    shape_error = _link_shape_error(raw)
    if shape_error:
        # Prefixed so the wizard can put this under the link field rather than in a
        # page-level banner — it is one field's problem, not the form's.
        raise HTTPException(status_code=400, detail=f"payway_link_invalid: {shape_error}")

    check = await payway_parser.verify_link(raw)
    if check.outcome == "not_found":
        raise HTTPException(
            status_code=400,
            detail=(
                "payway_link_not_found: ABA PayWay has no link at "
                f"{check.slug or raw}. Copy the share link again from the ABA app — "
                "a mistyped link takes payments nowhere."
            ),
        )

    # Runs for every outcome that reaches here — including `inconclusive`, because an
    # unverified store still takes payments, so a currency we cannot confirm must be
    # refused before the link is stored, not only when PayWay answers.
    _enforce_currency_allowed(payload, check)

    if check.verified:
        # The caller's own name wins when they gave one: it is what the payer sees in
        # their banking app, and the merchant knows their outlet better than the SSR
        # payload does. ABA's name fills the gap when they left it blank.
        if not (payload.merchant_name or "").strip() and check.merchant_name:
            payload.merchant_name = check.merchant_name
        return models.LINK_VERIFIED
    return models.LINK_UNVERIFIED

# Checkout branding. These render on /pay/{public_id} only for accounts that are
# entitled to white-label, so setting them is refused without the entitlement.
BRANDING_FIELDS = ("brand_color", "logo_image_url", "whitelabel_css")


def reject_unentitled_branding(account: models.Account, payload) -> None:
    """Allow writes that clear branding; refuse writes that would set it."""
    if account.whitelabel_enabled:
        return
    if any(getattr(payload, name, None) for name in BRANDING_FIELDS):
        raise HTTPException(status_code=403, detail="whitelabel_not_enabled")


async def plan_max_stores(
    session: AsyncSession, account: models.Account
) -> int | None:
    """The live plan's store allowance, or None when no plan is in force.

    `None` means "no allowance to apply", which is how both callers read it: as a ceiling
    on creating stores (`_enforce_max_stores`) and as a cap on holding them
    (`apply_store_cap`). It is the same kind of account — one with no `trial`/`active`
    subscription — and in both cases the truthful answer is that nothing is being sold.
    """
    return (
        await session.execute(
            select(models.Plan.max_stores)
            .join(
                models.PlanSubscription,
                models.PlanSubscription.plan_id == models.Plan.id,
            )
            .where(
                models.PlanSubscription.account_id == account.id,
                models.PlanSubscription.status.in_(["trial", "active"]),
            )
        )
    ).scalar_one_or_none()


async def create_store(session: AsyncSession, account: models.Account, payload: StoreCreate):
    reject_unentitled_branding(account, payload)
    store = models.Store(
        public_id=gen_public_id("st_"),
        account_id=account.id,
        created_via="api",
        name=payload.name,
        external_id=payload.external_id,
        city=payload.city,
        support_email=payload.support_email,
        redirect_success_url=payload.redirect_success_url,
        redirect_failure_url=payload.redirect_failure_url,
        telegram_chat_id=payload.telegram_chat_id,
        brand_color=payload.brand_color,
        logo_image_url=payload.logo_image_url,
        whitelabel_css=payload.whitelabel_css,
        status=models.STORE_DRAFT,
    )
    session.add(store)
    await session.flush()
    audit.record(
        session,
        actor=account,
        action="store.created",
        target_type="Store",
        target_id=store.id,
        details={"name": store.name, "external_id": store.external_id},
    )

    for link_payload in _links_from(payload):
        verification = await resolve_link(link_payload)
        await attach_link_to_store(
            session, store, link_payload, verification=verification
        )
        # Only a link PayWay confirmed promotes the store to active. An unverified
        # one is stored — so the merchant is not blocked, and can retry — but the
        # store keeps saying `draft`, because "active" is a claim about a
        # destination we have not been able to check.
        if verification == models.LINK_VERIFIED:
            store.status = models.STORE_ACTIVE
        audit.record(
            session,
            actor=account,
            action="store.link_set",
            target_type="Store",
            target_id=store.id,
            details={
                **_link_details(link_payload),
                "currency": normalize_currency(link_payload.currency),
                "verification": verification,
            },
        )

    await session.commit()
    await session.refresh(store)
    return store


async def _carry_forward_currency(
    session: AsyncSession,
    store: models.Store,
    payload: LinkIn | LinkCreate,
) -> None:
    """Keep the store's currency when a link payload omits it.

    `LinkCreate.currency` defaults to USD so a new store is unambiguous, but that
    same default makes a *partial* link update silently reset a KHR store to USD.
    Preserving the existing value when the field was not actually sent keeps a PATCH
    partial — otherwise an API caller updating only the link string would flip the
    currency and then fail the PayWay currency check with a confusing mismatch.
    """
    if "currency" in getattr(payload, "model_fields_set", set()):
        return
    existing = await load_links(session, store.id)
    if len(existing) == 1 and existing[0].currency:
        # Unambiguous: the store has one destination, so a link update is about that one.
        payload.currency = existing[0].currency
        return
    if len(existing) > 1:
        # Two destinations and no currency named. Guessing would replace the wrong payout
        # destination, which is the one mistake in this module that sends money elsewhere.
        raise HTTPException(
            status_code=400,
            detail=(
                "link_currency_required: this store has a link for each currency, so "
                "`currency` must say which one is being replaced."
            ),
        )


async def attach_link(
    session: AsyncSession,
    account: models.Account,
    store_public_id: str,
    payload: LinkIn,
) -> models.Store:
    res = await session.execute(
        select(models.Store).where(
            models.Store.account_id == account.id,
            models.Store.public_id == store_public_id,
        )
    )
    store = res.scalar_one_or_none()
    if store is None:
        raise HTTPException(status_code=404, detail="store_not_found")
    if store.status == models.STORE_DISABLED:
        raise HTTPException(status_code=400, detail="store_disabled")

    await _carry_forward_currency(session, store, payload)
    verification = await resolve_link(payload)
    await attach_link_to_store(session, store, payload, verification=verification)
    if verification == models.LINK_VERIFIED:
        store.status = models.STORE_ACTIVE
    audit.record(
        session,
        actor=account,
        action="store.link_set",
        target_type="Store",
        target_id=store.id,
        details={**_link_details(payload), "verification": verification},
    )
    await session.commit()
    await session.refresh(store)
    return store


async def attach_link_to_store(
    session: AsyncSession,
    store: models.Store,
    payload: LinkIn | LinkCreate,
    *,
    verification: str,
) -> None:
    """Write the destination. `verification` is required, not defaulted.

    The state of a link is the one thing this module cannot work out for itself, so
    every caller has to say where it came from: `resolve_link` for merchant-facing
    writes, an explicit `LINK_VERIFIED` for the operator console's own link, which
    is checked for shape there rather than probed.
    """
    currency = normalize_currency(getattr(payload, "currency", None))
    res = await session.execute(
        select(models.PaymentLink).where(
            models.PaymentLink.store_id == store.id,
            models.PaymentLink.currency == currency,
        )
    )
    link = res.scalar_one_or_none()
    values = dict(
        link_type=models.LINK_ABA_PAYWAY,
        raw_link=payload.raw_link,
        merchant_account_id=payload.merchant_account_id,
        merchant_name=payload.merchant_name,
        # The link's own currency, chosen when the store was set up. This used to be
        # hardcoded to USD, which meant the API accepted a KHR store and then stored
        # it as USD — silently. ABA settles a PayWay link in one currency, so the
        # link is where that fact belongs, and a store that takes both holds one link
        # per currency rather than a link that claims to be two things.
        currency=currency,
        verification=verification,
        status="active",
    )
    if link is None:
        link = models.PaymentLink(store_id=store.id, **values)
        session.add(link)
    else:
        for key, value in values.items():
            setattr(link, key, value)


async def list_stores(session: AsyncSession, account: models.Account) -> list[models.Store]:
    res = await session.execute(
        select(models.Store)
        .where(models.Store.account_id == account.id)
        .order_by(models.Store.id)
    )
    return list(res.scalars().all())


async def get_store(
    session: AsyncSession, account: models.Account, store_public_id: str
) -> models.Store:
    res = await session.execute(
        select(models.Store).where(
            models.Store.account_id == account.id,
            models.Store.public_id == store_public_id,
        )
    )
    store = res.scalar_one_or_none()
    if store is None:
        raise HTTPException(status_code=404, detail="store_not_found")
    return store


async def disable_store(
    session: AsyncSession, account: models.Account, store_public_id: str
) -> models.Store:
    store = await get_store(session, account, store_public_id)
    store.status = models.STORE_DISABLED
    audit.record(
        session,
        actor=account,
        action="store.disabled",
        target_type="Store",
        target_id=store.id,
        details={"name": store.name},
    )
    await session.commit()
    return store


async def enable_store(
    session: AsyncSession, account: models.Account, store_public_id: str
) -> models.Store:
    """Bring a disabled store back.

    `disable_store` had no counterpart, and both `update_store` and `set_store_link`
    refuse a disabled store with `store_disabled` — so in practice disabling was
    one-way: the merchant's own dashboard offers the button, one press stops the
    store's payment links, keys and webhooks from working, and the only route back
    was a manual UPDATE on the database.

    The status it returns to is derived rather than remembered, because
    `disable_store` overwrites whatever was there. `active` only when the store still
    has a payment link; otherwise `draft`. Restoring `active` unconditionally would
    advertise a store as able to take payments when it has no destination to send
    them to — which is the state the link check in `create_payment` exists to catch.
    """
    store = await get_store(session, account, store_public_id)
    if store.status != models.STORE_DISABLED:
        # Already live. Nothing changed, so nothing is recorded — the same rule
        # `update_store` follows for an empty PATCH.
        return store

    has_link = (
        await session.execute(
            select(models.PaymentLink.id).where(
                models.PaymentLink.store_id == store.id
            )
        )
    ).scalar_one_or_none()
    restored = models.STORE_ACTIVE if has_link is not None else models.STORE_DRAFT
    store.status = restored
    audit.record(
        session,
        actor=account,
        action="store.enabled",
        target_type="Store",
        target_id=store.id,
        details={"name": store.name, "status": restored},
    )
    await session.commit()
    await session.refresh(store)
    return store


async def _probe_and_record(
    session: AsyncSession,
    store: models.Store,
    links: list[models.PaymentLink],
    *,
    actor: models.Account | None,
) -> list[tuple[models.PaymentLink, str]]:
    """Probe every link, then write the verdicts. Returns (link, verdict) pairs.

    Every probe runs before any write: a store holding USD and KHR must not be
    half-re-checked because PayWay refused the second one, and a refusal has to leave
    the stored row exactly as it was. A verdict that matches what is already on file is
    not written at all — the rule `update_store` follows for an empty PATCH — so a
    retry cannot inflate the trail.

    `actor` is the merchant on the retry button and None on the hourly sweep, where the
    platform asked rather than a person.
    """
    results: list[tuple[models.PaymentLink, str]] = []
    for link in links:
        verification = await resolve_link(
            LinkIn(
                raw_link=link.raw_link,
                merchant_account_id=link.merchant_account_id,
                merchant_name=link.merchant_name,
                # The column is `String(8)`, but every write goes through LinkCreate,
                # which accepts only the two normalized codes — so this narrowing is a
                # statement of the invariant rather than a hope about arbitrary rows.
                currency=cast(Literal["USD", "KHR"], link.currency),
            )
        )
        results.append((link, verification))

    for link, verification in results:
        if link.verification == verification:
            continue
        previous = link.verification
        link.verification = verification
        audit.record(
            session,
            actor=actor,
            action="store.link_verified",
            target_type="Store",
            target_id=store.id,
            details={
                "currency": link.currency,
                "verification": verification,
                "previous": previous,
            },
        )
    return results


def _promote_when_confirmed(
    store: models.Store, results: list[tuple[models.PaymentLink, str]]
) -> bool:
    """Lift a draft store once a destination is confirmed. Never the other way.

    One confirmed destination is enough: a store holding USD and KHR is live as soon as
    either settles, and `create_payment` refuses a currency it has no link for. An
    `active` store is left alone, because "we could not check" is our problem and not a
    reason to stop the merchant selling.
    """
    if store.status != models.STORE_DRAFT:
        return False
    if not any(verification == models.LINK_VERIFIED for _, verification in results):
        return False
    store.status = models.STORE_ACTIVE
    return True


async def remove_link(
    session: AsyncSession,
    account: models.Account,
    store_public_id: str,
    currency: str | None = None,
) -> models.Store:
    """Delete one destination, and let the store fall back to `draft` if it was the last.

    The write paths could only add or replace: clearing a field in Settings and saving
    silently left the old link in place, so a merchant could not go from two currencies
    to one, or take a wrong destination out at all without replacing it with another.

    `currency` names which one when the store holds both. With one link the currency is
    optional, because there is only one answer — the same reasoning `_carry_forward_currency`
    follows for updates.

    The status is derived, not remembered: a store that loses its last destination says
    `draft`, because `active` is a claim that a destination exists. Removing one of two
    leaves an `active` store active — it still settles in the currency that remains.
    """
    store = await get_store(session, account, store_public_id)
    if store.status == models.STORE_DISABLED:
        # As everywhere else here: a disabled store is left alone until `enable`.
        raise HTTPException(status_code=400, detail="store_disabled")

    links = await load_links(session, store.id)
    if not links:
        raise HTTPException(status_code=404, detail="link_not_found")

    wanted = normalize_currency(currency) if currency else None
    target: models.PaymentLink | None
    if wanted is None:
        if len(links) > 1:
            raise HTTPException(
                status_code=400,
                detail=(
                    "link_currency_required: this store has a link for each currency, so "
                    "`currency` must say which one is being removed."
                ),
            )
        target = links[0]
    else:
        target = next((link for link in links if link.currency == wanted), None)
        if target is None:
            raise HTTPException(status_code=404, detail="link_not_found")

    remaining = len(links) - 1
    await session.delete(target)
    audit.record(
        session,
        actor=account,
        action="store.link_removed",
        target_type="Store",
        target_id=store.id,
        details={
            "currency": target.currency,
            "merchant_account_id": target.merchant_account_id,
            "verification": target.verification,
            "status": models.STORE_DRAFT if remaining == 0 else store.status,
        },
    )
    if remaining == 0 and store.status == models.STORE_ACTIVE:
        store.status = models.STORE_DRAFT

    await session.commit()
    await session.refresh(store)
    return store


async def verify_links(
    session: AsyncSession, account: models.Account, store_public_id: str
) -> models.Store:
    """Re-check the store's stored links against PayWay, and promote it if confirmed.

    Verification is settled once, where a link is written. When PayWay was unreachable
    at that moment the link is stored `unverified` and the store stays `draft` — and
    nothing used to look again, so a perfectly good destination could sit behind a
    draft badge indefinitely while still taking payments. This is the retry that
    merchant needed, without asking them to paste a link they already gave us.

    No link is not an error: there is nothing to confirm, so the store comes back
    exactly as it was.
    """
    store = await get_store(session, account, store_public_id)
    if store.status == models.STORE_DISABLED:
        # Same rule the other writes here follow: a disabled store is left alone until
        # `enable_store` reverses the operator's or merchant's decision.
        raise HTTPException(status_code=400, detail="store_disabled")

    links = await load_links(session, store.id)
    if not links:
        return store

    results = await _probe_and_record(session, store, links, actor=account)
    _promote_when_confirmed(store, results)

    await session.commit()
    await session.refresh(store)
    return store


async def reverify_unconfirmed_links(
    session: AsyncSession, *, limit: int = 25
) -> dict[str, int]:
    """The slow second look: re-probe links that were never confirmed.

    A link is checked once, where it is written, so a store created during an ABA
    outage keeps saying `draft` until somebody presses the retry button. This is the
    pass that does not need them to: oldest-written link first, one bounded batch, so
    an outage becomes a handful of retries instead of a poll loop.

    Only what is actually unconfirmed is probed, and only stores that are not disabled
    — a disabled store is left untouched until `enable`, exactly as on the write paths.
    A refusal from PayWay (a slug it no longer knows) is logged and skipped rather than
    written: the stored link stays as it was, and the next pass tries again.
    """
    rows = (
        await session.execute(
            select(models.PaymentLink.store_id)
            .join(models.Store, models.Store.id == models.PaymentLink.store_id)
            .where(
                models.PaymentLink.verification == models.LINK_UNVERIFIED,
                models.PaymentLink.link_type == models.LINK_ABA_PAYWAY,
                models.Store.status != models.STORE_DISABLED,
            )
            # Oldest check first, so a store that has waited longest is next.
            .order_by(models.PaymentLink.updated_at.asc(), models.PaymentLink.id.asc())
            # At most one link per currency, so two rows per store at most; the extra
            # rows are dropped after de-duplication and are what keeps the batch full.
            .limit(limit * 2)
        )
    ).all()
    store_ids = list(dict.fromkeys(row.store_id for row in rows))[:limit]

    summary = {"checked": 0, "promoted": 0, "refused": 0, "failed": 0}
    for store_id in store_ids:
        store = await session.get(models.Store, store_id)
        if store is None or store.status == models.STORE_DISABLED:
            continue
        links = await load_links(session, store.id)
        if not links:
            continue
        try:
            results = await _probe_and_record(session, store, links, actor=None)
        except HTTPException as exc:
            # PayWay no longer knows this link, or refuses its currency. Nothing is
            # written, the sweep carries on with the next store, and the refusal is
            # visible to an operator instead of silently retried forever.
            summary["refused"] += 1
            log.warning(
                "re-check refused for store %s: %s", store.public_id, exc.detail
            )
            continue
        except Exception:  # noqa: BLE001
            # One store must not stop the pass: a bug in one probe would otherwise
            # leave every later store unchecked until the next release.
            summary["failed"] += 1
            log.exception("re-check crashed for store %s", store.public_id)
            continue

        summary["checked"] += 1
        if _promote_when_confirmed(store, results):
            summary["promoted"] += 1
        # Per store, so the outbound probes of the next store do not run inside this
        # one's transaction.
        await session.commit()

    return summary


async def apply_store_cap(
    session: AsyncSession, account: models.Account, *, max_stores: int | None
) -> list[models.Store]:
    """Hold the stores an account no longer has an allowance for, oldest first.

    The consequence of moving to a plan smaller than the account's store count. It does
    **not** delete anything, does **not** touch `status`, and does not touch keys or
    webhooks: see `models.Store.billing_suspended_at` for why the hold is a flag rather than
    a status, and D14 for why keys and webhooks are left alone — a key is a credential
    rather than capacity, so a held store refuses it anyway, and revoking keys would break a
    live integration for no enforcement at all.

    **The survivors are the lowest-id stores**, which is what makes the default
    deterministic. A merchant whose real business is a different store is not stranded: the
    billing page offers a chooser, and that store is the income that funds the next payment.

    Idempotent in both directions, and that is the load-bearing property. It counts what is
    *currently* unheld rather than re-deriving a set from scratch, so once a merchant has
    re-picked their stores the count matches the allowance and a re-run is a no-op instead of
    undoing their choice. Short of the allowance it releases the most recently held first, so
    an upgrade restores in reverse order.

    A store an operator disabled for abuse is never released by this: its flag was never set.

    The caller commits.
    """
    if max_stores is None:
        return []

    stores = list(
        (
            await session.execute(
                select(models.Store)
                .where(models.Store.account_id == account.id)
                .order_by(models.Store.id)
            )
        )
        .scalars()
        .all()
    )
    held = [s for s in stores if s.billing_suspended_at is not None]
    free = [s for s in stores if s.billing_suspended_at is None]
    now = models.utcnow()

    if len(free) > max_stores:
        # Newest first, so the oldest keep working — the default the notice named.
        surplus = sorted(free, key=lambda s: s.id, reverse=True)[: len(free) - max_stores]
        for store in surplus:
            store.billing_suspended_at = now
            store.updated_at = now
        await session.flush()
        return sorted(surplus, key=lambda s: s.id)

    if len(free) < max_stores and held:
        # Highest id first, which is the exact mirror of how they were held — and by id
        # rather than by `billing_suspended_at`, because SQLite hands back naive datetimes
        # and sorting those against an aware `now` would raise.
        shortage = sorted(held, key=lambda s: s.id, reverse=True)[: max_stores - len(free)]
        for store in shortage:
            store.billing_suspended_at = None
            store.updated_at = now
        await session.flush()
        return []

    return []


class StoreSlotMove(NamedTuple):
    """The result of one slot swap.

    `moved` is not `displaced is not None`: a store brought back on a plan with room
    displaces nothing and still changed.
    """

    store: models.Store
    displaced: models.Store | None
    moved: bool


async def move_store_slot(
    session: AsyncSession, account: models.Account, store_public_id: str
) -> StoreSlotMove:
    """Bring a billing-held store back, holding whichever store makes room for it.

    The merchant's half of the store cap. `apply_store_cap` picks the survivors
    deterministically — the oldest — so a downgrade never blocks on a decision, and this
    is how a merchant whose real business is a different store gets it back. Leaving them
    stuck with the platform's arbitrary choice would cost them the income that funds their
    next payment (§7.6).

    **The allowance is preserved, not exceeded.** The store comes back and exactly one live
    store takes its place on the held side, so the count is the same before and after: never
    six, never four. On a plan with room nothing is displaced, because there is nothing to
    make room for. Counting from the current set rather than re-deriving one is what keeps
    this and a later `apply_store_cap` in agreement — a re-run after a merchant has
    re-picked finds the count already at the allowance and changes nothing.

    **Refused for a store an operator disabled.** `STORE_DISABLED` is an abuse decision,
    not a billing hold, and this route cannot reverse it — `enable_store` is the route that
    can. The two are separately answerable on purpose (§7.6).

    The caller commits.
    """
    # Serialise the swap per account, and take the lock *before* reading anything else.
    # Two chooser clicks arriving together would otherwise both read the same live set and
    # both release a store, leaving one more live than the plan allows; and a store read
    # before the lock is never refreshed afterwards, because a session keeps the state it
    # already has for a row it has loaded. Postgres honours the clause; SQLite ignores it,
    # and its single writer serialises the same two requests anyway.
    await session.execute(
        select(models.Account.id).where(models.Account.id == account.id).with_for_update()
    )

    store = await get_store(session, account, store_public_id)

    if store.status == models.STORE_DISABLED:
        raise HTTPException(status_code=409, detail="store_disabled")

    if store.billing_suspended_at is None:
        # Already live. Nothing changed, so nothing is recorded — the same rule
        # `enable_store` follows, and the reason a double-click writes one audit row.
        return StoreSlotMove(store=store, displaced=None, moved=False)

    max_stores = await plan_max_stores(session, account)
    now = models.utcnow()

    store.billing_suspended_at = None
    store.updated_at = now
    # Flushed before the count is read so the store being brought back is part of the set
    # the surplus is measured against: otherwise it would look like a store that still
    # needs a slot making.
    await session.flush()

    displaced: list[models.Store] = []
    if max_stores is not None:
        live = list(
            (
                await session.execute(
                    select(models.Store)
                    .where(
                        models.Store.account_id == account.id,
                        models.Store.billing_suspended_at.is_(None),
                    )
                    .order_by(models.Store.id)
                )
            )
            .scalars()
            .all()
        )
        surplus = len(live) - max_stores
        if surplus > 0:
            # Newest first, the mirror of how the downgrade held them, and never the store
            # the merchant just chose.
            candidates = sorted(
                (s for s in live if s.id != store.id), key=lambda s: s.id, reverse=True
            )
            for victim in candidates[:surplus]:
                victim.billing_suspended_at = now
                victim.updated_at = now
                displaced.append(victim)
            await session.flush()

    audit.record(
        session,
        actor=account,
        action="store.slot_moved",
        target_type="Store",
        target_id=store.id,
        details={
            "name": store.name,
            "displaced_id": displaced[0].id if displaced else None,
            "displaced_name": displaced[0].name if displaced else None,
        },
    )
    await session.commit()
    await session.refresh(store)
    for row in displaced:
        await session.refresh(row)
    return StoreSlotMove(
        store=store, displaced=displaced[0] if displaced else None, moved=True
    )


async def update_store(
    session: AsyncSession, account: models.Account, store_public_id: str, payload: StorePatch
) -> models.Store:
    store = await get_store(session, account, store_public_id)
    if store.status == models.STORE_DISABLED:
        raise HTTPException(status_code=400, detail="store_disabled")
    reject_unentitled_branding(account, payload)
    payload.apply_to(store)
    if payload.model_fields_set:
        # The fields the call submitted. An empty PATCH changed nothing, so it is
        # not recorded at all.
        audit.record(
            session,
            actor=account,
            action="store.updated",
            target_type="Store",
            target_id=store.id,
            details={"fields": sorted(payload.model_fields_set)},
        )
    if payload.link is not None:
        await _carry_forward_currency(session, store, payload.link)
    for link_payload in _links_from(payload):
        verification = await resolve_link(link_payload)
        await attach_link_to_store(
            session, store, link_payload, verification=verification
        )
        if verification == models.LINK_VERIFIED and store.status == models.STORE_DRAFT:
            store.status = models.STORE_ACTIVE
        audit.record(
            session,
            actor=account,
            action="store.link_set",
            target_type="Store",
            target_id=store.id,
            details={
                **_link_details(link_payload),
                "currency": normalize_currency(link_payload.currency),
                "verification": verification,
            },
        )
    await session.commit()
    await session.refresh(store)
    return store


def primary_link(links: list[models.PaymentLink]) -> models.PaymentLink | None:
    """The store's default destination: USD when it has one, else the one it has.

    Deterministic on purpose, and stable as a second link is added — a store that has
    always taken dollars keeps reporting its dollar link as `link` when riel is
    configured beside it, so an integrator that only reads `link` sees no change.
    """
    for link in links:
        if normalize_currency(link.currency) == "USD":
            return link
    return links[0] if links else None


async def load_links(session: AsyncSession, store_id: int) -> list[models.PaymentLink]:
    """Every destination the store holds, oldest first — at most one per currency."""
    res = await session.execute(
        select(models.PaymentLink)
        .where(models.PaymentLink.store_id == store_id)
        .order_by(models.PaymentLink.id)
    )
    return list(res.scalars().all())


async def load_link(
    session: AsyncSession, store_id: int, currency: str | None = None
) -> models.PaymentLink | None:
    """The store's link for a currency, or its primary one when none is named."""
    if currency is None:
        return primary_link(await load_links(session, store_id))
    res = await session.execute(
        select(models.PaymentLink).where(
            models.PaymentLink.store_id == store_id,
            models.PaymentLink.currency == normalize_currency(currency),
        )
    )
    return res.scalar_one_or_none()

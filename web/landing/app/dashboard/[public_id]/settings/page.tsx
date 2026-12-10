"use client";

import { useCallback, useEffect, useState } from "react";

import { CopyField } from "@/components/portal/CopyField";
import { readApiError } from "@/components/portal/apiError";
import { useSession } from "@/components/portal/useSession";

function paywaySlug(input: string): string {
  const s = input.trim();
  const last = s.split(/[?#]/)[0].split("/").filter(Boolean).pop();
  return last || s;
}

type StoreLink = {
  link_type?: string | null;
  raw_link?: string | null;
  merchant_account_id?: string | null;
  merchant_name?: string | null;
  currency?: string | null;
  // The result of the last check against ABA PayWay: `verified` when ABA confirmed
  // the slug, `unverified` when the check could not be completed. Only a confirmed
  // link makes the store `active`, which is why this is shown to the merchant.
  verification?: string | null;
  [k: string]: unknown;
};

type StoreSettings = {
  id: string;
  name?: string;
  // `draft` until a link is confirmed, `active` once it is, `disabled` when someone
  // stopped it. Shown beside the link panel so the merchant sees the state the
  // re-check changes.
  status?: string;
  city?: string;
  external_id?: string | null;
  support_email?: string | null;
  brand_color?: string | null;
  redirect_success_url?: string | null;
  redirect_failure_url?: string | null;
  logo_image_url?: string | null;
  whitelabel_css?: string | null;
  link?: StoreLink | null;
  // One destination per currency. `link` is still sent as the primary one, so a store
  // read through an older client is unaffected.
  links?: StoreLink[] | null;
  telegram_chat_id?: string | null;
  [k: string]: unknown;
};

// There is no store-level public payment page: a customer page is minted per
// payment (`/pay/{payment_public_id}`) and the merchant shares that checkout
// URL. A store-level link is therefore not a thing to advertise.

export default function StoreSettingsPage({
  params,
}: {
  params: { public_id: string };
}) {
  const publicId = params.public_id;
  const { profile } = useSession();
  // Checkout branding is an entitlement the backend enforces; unpaid accounts get
  // the fields locked here rather than a 403 on save.
  const brandingLocked = profile?.whitelabel_enabled !== true;

  const [loading, setLoading] = useState(true);
  const [settings, setSettings] = useState<StoreSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);
  const [actionError, setActionError] = useState<string | null>(null);

  const [name, setName] = useState("");
  const [city, setCity] = useState("");
  const [externalId, setExternalId] = useState("");
  const [supportEmail, setSupportEmail] = useState("");
  const [brandColor, setBrandColor] = useState("");
  const [successRedirect, setSuccessRedirect] = useState("");
  const [failureRedirect, setFailureRedirect] = useState("");
  const [logoImageUrl, setLogoImageUrl] = useState("");
  const [whitelabelCss, setWhitelabelCss] = useState("");
  const [storeSaving, setStoreSaving] = useState(false);
  const [storeSuccess, setStoreSuccess] = useState<string | null>(null);
  const [storeError, setStoreError] = useState<string | null>(null);

  // One destination per currency. ABA fixes a link's currency when the link is created,
  // so a store that takes dollars and riel holds one link of each.
  const [usdLink, setUsdLink] = useState("");
  const [usdMerchantName, setUsdMerchantName] = useState("");
  const [khrLink, setKhrLink] = useState("");
  const [khrMerchantName, setKhrMerchantName] = useState("");
  // Mirrors the API's `ENABLE_KHR_CURRENCY`; the backend refuses KHR when it is off.
  // An already-KHR store still shows its link even if the field is not offered for new
  // stores, so nobody loses sight of a destination that exists.
  const khrEnabled = process.env.NEXT_PUBLIC_ENABLE_KHR === "true";
  const [paywayUnsupported, setPaywayUnsupported] = useState(false);
  // The links as the API last answered them. `verification` is the result of a probe
  // rather than something the merchant sets, so it is read back after every write
  // instead of being kept as a separate piece of state that could drift.
  const [storedLinks, setStoredLinks] = useState<StoreLink[]>([]);
  // Mirrors the store's `status` as the API last answered it, so the panel can say
  // "draft" and then "active" when a re-check succeeds — without a page reload.
  const [storeStatus, setStoreStatus] = useState<string | null>(null);
  const [plSaving, setPlSaving] = useState(false);
  const [verifying, setVerifying] = useState(false);
  // Which currency's destination is being deleted, so only that button shows progress.
  const [removingCurrency, setRemovingCurrency] = useState<"USD" | "KHR" | null>(
    null,
  );
  const [plSuccess, setPlSuccess] = useState<string | null>(null);
  const [plError, setPlError] = useState<string | null>(null);

  const [telegramChatId, setTelegramChatId] = useState("");
  const [tgSaving, setTgSaving] = useState(false);
  const [tgSuccess, setTgSuccess] = useState<string | null>(null);
  const [tgError, setTgError] = useState<string | null>(null);
  const [tgTestSending, setTgTestSending] = useState(false);
  const [tgTestResult, setTgTestResult] = useState<string | null>(null);

  /**
   * Write the API's answer back into the form and the stored copy.
   *
   * Both a save and a re-check answer with the whole store, so every path that holds a
   * fresh answer goes through here — otherwise the panel could show a link whose
   * verification state, or a store whose status, came from an answer since replaced.
   */
  const syncLinks = useCallback((data: StoreSettings) => {
    const links = data.links ?? (data.link ? [data.link] : []);
    const legacyUnsupported = links.some(
      (candidate) => candidate?.link_type === "bakong_id",
    );
    setPaywayUnsupported(legacyUnsupported);
    setStoredLinks(links);
    setStoreStatus((data.status || "").toLowerCase() || null);
    const linkFor = (wanted: "USD" | "KHR") =>
      links.find(
        (candidate) => (candidate?.currency || "").toUpperCase() === wanted,
      ) ?? null;
    const usd = linkFor("USD");
    const khr = linkFor("KHR");
    setUsdLink(legacyUnsupported ? "" : usd?.raw_link || "");
    setUsdMerchantName(legacyUnsupported ? "" : usd?.merchant_name || "");
    setKhrLink(legacyUnsupported ? "" : khr?.raw_link || "");
    setKhrMerchantName(legacyUnsupported ? "" : khr?.merchant_name || "");
  }, []);

  useEffect(() => {
    let alive = true;
    setLoadError(null);
    setNotFound(false);
    (async () => {
      try {
        const res = await fetch(`/api/v1/stores/${publicId}`, {
          credentials: "include",
        });
        if (res.status === 404) {
          if (alive) setNotFound(true);
          return;
        }
        // A failed read used to fall through to the empty form below, which reads as
        // "this store has no settings" — and then a save would overwrite the real
        // ones with blanks.
        if (!res.ok) throw new Error(await readApiError(res));
        const data = (await res.json()) as StoreSettings;
        if (alive) {
          setSettings(data);
          setName(data.name || "");
          setCity(data.city || "");
          setExternalId(data.external_id || "");
          setSupportEmail(data.support_email || "");
          setBrandColor(data.brand_color || "");
          setSuccessRedirect(data.redirect_success_url || "");
          setFailureRedirect(data.redirect_failure_url || "");
          setLogoImageUrl(data.logo_image_url || "");
          setWhitelabelCss(data.whitelabel_css || "");
          syncLinks(data);
          setTelegramChatId(data.telegram_chat_id || "");
        }
      } catch (e) {
        if (alive) setLoadError(e instanceof Error ? e.message : String(e));
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, [publicId, reloadKey, syncLinks]);

  useEffect(() => {
    if (storeSuccess) {
      const id = setTimeout(() => setStoreSuccess(null), 2500);
      return () => clearTimeout(id);
    }
  }, [storeSuccess]);

  // The API refuses a blank name (`StorePatch.name` is `min_length=1`) and answers a
  // 422 whose body is a list of validation objects — which reads as a broken form
  // rather than "you cleared a required field". Caught here instead, next to the
  // input, before the request is made. The city is checked for the same reason and
  // because the column is NOT NULL.
  const nameError = name.trim() === "" ? "A store needs a name." : null;
  const cityError = city.trim() === "" ? "A store needs a city." : null;
  const storeFormValid = nameError === null && cityError === null;

  const handleStoreSave = useCallback(
    async (e: React.FormEvent) => {
      e.preventDefault();
      if (!storeFormValid) return;
      setStoreSaving(true);
      setStoreError(null);
      setStoreSuccess(null);
      setActionError(null);
      try {
        const body: Record<string, unknown> = {
          name: name.trim(),
          city: city.trim(),
          external_id: externalId.trim() || null,
          support_email: supportEmail || null,
          redirect_success_url: successRedirect || null,
          redirect_failure_url: failureRedirect || null,
        };
        if (!brandingLocked) {
          body.brand_color = brandColor || null;
          body.logo_image_url = logoImageUrl || null;
          body.whitelabel_css = whitelabelCss || null;
        }
        const res = await fetch(`/api/v1/stores/${publicId}`, {
          method: "PATCH",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!res.ok) throw new Error(await readApiError(res));
        setStoreSuccess("Saved!");
      } catch (e) {
        setStoreError(e instanceof Error ? e.message : String(e));
      } finally {
        setStoreSaving(false);
      }
    },
    [
      name,
      city,
      storeFormValid,
      externalId,
      supportEmail,
      brandColor,
      successRedirect,
      failureRedirect,
      logoImageUrl,
      whitelabelCss,
      brandingLocked,
      publicId,
    ],
  );

  const handlePaymentLinkSave = useCallback(
    async (e: React.FormEvent) => {
      e.preventDefault();
      setPlSaving(true);
      setPlError(null);
      setPlSuccess(null);
      setActionError(null);
      try {
        const links: Record<string, unknown>[] = [];
        if (usdLink.trim()) {
          links.push({
            raw_link: usdLink.trim(),
            merchant_account_id: paywaySlug(usdLink),
            merchant_name: usdMerchantName.trim() || name.trim(),
            currency: "USD",
          });
        }
        if (khrLink.trim()) {
          links.push({
            raw_link: khrLink.trim(),
            merchant_account_id: paywaySlug(khrLink),
            merchant_name: khrMerchantName.trim() || name.trim(),
            currency: "KHR",
          });
        }
        if (links.length === 0) {
          setPlError("Paste at least one ABA PayWay link.");
          setPlSaving(false);
          return;
        }
        // Both destinations in one PATCH when there are two, so a rejection writes
        // neither rather than leaving the store half-configured.
        const body: Record<string, unknown> =
          links.length === 1 ? { link: links[0] } : { links };
        const res = await fetch(`/api/v1/stores/${publicId}`, {
          method: "PATCH",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!res.ok) {
          // A rejected link comes back with a machine prefix; `readApiError` strips
          // it and turns known codes into prose.
          throw new Error(await readApiError(res));
        }
        // The answer carries the probe's verdict. Taking it here is what lets the panel
        // say whether the link is confirmed instead of just "Saved!" — the two are
        // different states, and only one of them makes the store live.
        const saved = (await res.json()) as StoreSettings;
        syncLinks(saved);
        const unconfirmed = (saved.links ?? (saved.link ? [saved.link] : [])).some(
          (candidate) => candidate?.verification === "unverified",
        );
        setPlSuccess(
          unconfirmed
            ? "Saved. ABA PayWay has not confirmed this link yet, so the store stays a draft — it still takes payments. Re-check it below in a moment."
            : "Saved. ABA PayWay confirmed the link.",
        );
      } catch (e) {
        setPlError(e instanceof Error ? e.message : String(e));
      } finally {
        setPlSaving(false);
      }
    },
    [usdLink, usdMerchantName, khrLink, khrMerchantName, name, publicId, syncLinks],
  );

  /** Re-check the link already on the store. No body: the destination is stored. */
  const handleVerifyLink = useCallback(async () => {
    setVerifying(true);
    setPlError(null);
    setPlSuccess(null);
    setActionError(null);
    try {
      const res = await fetch(`/api/v1/stores/${publicId}/link/verify`, {
        method: "POST",
        credentials: "include",
      });
      if (!res.ok) throw new Error(await readApiError(res));
      const data = (await res.json()) as StoreSettings;
      syncLinks(data);
      const unconfirmed = (data.links ?? (data.link ? [data.link] : [])).some(
        (candidate) => candidate?.verification === "unverified",
      );
      setPlSuccess(
        unconfirmed
          ? "ABA PayWay still has not confirmed the link. It takes payments either way — try again in a moment."
          : "ABA PayWay confirmed the link. This store is live.",
      );
    } catch (e) {
      setPlError(e instanceof Error ? e.message : String(e));
    } finally {
      setVerifying(false);
    }
  }, [publicId, syncLinks]);

  /**
   * Delete one destination.
   *
   * Replacing a link was the only option: clearing the field and saving left the old
   * one on the store, so going from two currencies to one had no path at all. The
   * confirm spells out the consequence, because removing the last destination drops the
   * store to a draft and new payments stop — while codes already issued keep working.
   */
  const handleRemoveLink = useCallback(
    async (currency: "USD" | "KHR") => {
      if (
        !window.confirm(
          `Remove the ${currency} payment link?\n\nNew ${currency} payments are refused until you add another, and the store goes back to a draft if this was its last destination. Codes already issued are not affected.`,
        )
      ) {
        return;
      }
      setRemovingCurrency(currency);
      setPlError(null);
      setPlSuccess(null);
      setActionError(null);
      try {
        const res = await fetch(
          `/api/v1/stores/${publicId}/link?currency=${currency}`,
          { method: "DELETE", credentials: "include" },
        );
        if (!res.ok) throw new Error(await readApiError(res));
        const data = (await res.json()) as StoreSettings;
        syncLinks(data);
        setPlSuccess(
          (data.status || "").toLowerCase() === "draft"
            ? "Link removed. This store has no destination now, so it is a draft and cannot mint a code until you add one."
            : "Link removed. The store still settles through its other destination.",
        );
      } catch (e) {
        setPlError(e instanceof Error ? e.message : String(e));
      } finally {
        setRemovingCurrency(null);
      }
    },
    [publicId, syncLinks],
  );

  const handleTelegramSave = useCallback(
    async (e: React.FormEvent) => {
      e.preventDefault();
      setTgSaving(true);
      setTgError(null);
      setTgSuccess(null);
      setActionError(null);
      try {
        const body: Record<string, unknown> = {
          telegram_chat_id: telegramChatId || null,
        };
        const res = await fetch(`/api/v1/stores/${publicId}`, {
          method: "PATCH",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!res.ok) throw new Error(await readApiError(res));
        setTgSuccess("Saved!");
      } catch (e) {
        setTgError(e instanceof Error ? e.message : String(e));
      } finally {
        setTgSaving(false);
      }
    },
    [telegramChatId, publicId],
  );

  const handleSendTestTelegram = useCallback(async () => {
    setTgTestSending(true);
    setTgTestResult(null);
    setActionError(null);
    try {
      const res = await fetch(`/api/v1/stores/${publicId}/telegram/test`, {
        method: "POST",
        credentials: "include",
      });
      let msg = "";
      try {
        const json = (await res.json()) as { ok?: boolean; chat_id?: string; message?: string };
        msg = JSON.stringify(json);
      } catch {
        msg = await res.text().catch(() => "");
      }
      if (res.ok) {
        setTgTestResult(`Test sent: ${msg}`);
      } else {
        setTgTestResult(`Test failed: ${msg || `HTTP ${res.status}`}`);
      }
    } catch (e) {
      setTgTestResult(
        `Network error: ${e instanceof Error ? e.message : String(e)}`,
      );
    } finally {
      setTgTestSending(false);
    }
  }, [publicId]);

  useEffect(() => {
    if (tgTestResult) {
      const id = setTimeout(() => setTgTestResult(null), 4000);
      return () => clearTimeout(id);
    }
  }, [tgTestResult]);

  // What ABA PayWay last said about each destination, and whether the form has been
  // edited since. A re-check probes the *stored* link, so it is only offered when the
  // fields still match what is on the store — otherwise it would report on a link the
  // merchant has already replaced on screen.
  const storedFor = (wanted: "USD" | "KHR") =>
    storedLinks.find(
      (candidate) => (candidate?.currency || "").toUpperCase() === wanted,
    ) ?? null;
  const usdStored = storedFor("USD");
  const khrStored = storedFor("KHR");
  const usdVerification = usdStored?.verification ?? null;
  const khrVerification = khrStored?.verification ?? null;
  const hasStoredLink = storedLinks.length > 0 && !paywayUnsupported;
  const linksEditedSinceCheck =
    usdLink.trim() !== (usdStored?.raw_link || "").trim() ||
    khrLink.trim() !== (khrStored?.raw_link || "").trim();
  const anyLinkUnconfirmed =
    usdVerification === "unverified" || khrVerification === "unverified";

  return (
    <div>
      <div className="dash-page-head">
        <div>
          <h2 className="dash-page-title">Store settings</h2>
          <div className="dash-page-subtitle">
            Configure store details, payment links, and notifications
          </div>
        </div>
      </div>

      {loading ? (
        <div className="dash-info">Loading store settings…</div>
      ) : notFound ? (
        <div className="dash-empty">
          Store not found.
          <div className="dash-empty-desc">
            Nothing matches <code className="dash-code-mono">{publicId}</code>. It
            may have been removed.{" "}
            <a className="dash-link-btn" href="/dashboard/stores">
              Back to stores
            </a>
          </div>
        </div>
      ) : loadError || !settings ? (
        <div className="dash-warn">
          This store&rsquo;s settings could not be loaded, so the form is not shown
          — saving blanks over values we never read is worse than showing nothing.
          <div className="dash-empty-cta-row">
            <button
              type="button"
              className="dash-btn dash-btn-secondary dash-btn-sm"
              onClick={() => setReloadKey((k) => k + 1)}
            >
              Retry
            </button>
          </div>
        </div>
      ) : (
        <>
          {actionError && (
            <div className="dash-form-alert dash-form-alert-error">
              {actionError}
            </div>
          )}

          <div className="dash-panel">
            <div className="dash-panel-title">Store</div>
            <form className="dash-form" onSubmit={handleStoreSave}>
              {storeSuccess && (
                <div className="dash-form-alert dash-form-alert-success">
                  {storeSuccess}
                </div>
              )}
              {storeError && (
                <div className="dash-form-alert dash-form-alert-error">
                  {storeError}
                </div>
              )}

              <div className="dash-form-row">
                <div className="dash-field">
                  <label htmlFor="ss-name">Name</label>
                  <input
                    id="ss-name"
                    type="text"
                    className="dash-input"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    placeholder="My store"
                    maxLength={120}
                    aria-invalid={nameError !== null}
                  />
                  {nameError && <div className="dash-field-error">{nameError}</div>}
                </div>
                <div className="dash-field">
                  <label htmlFor="ss-city">City</label>
                  <input
                    id="ss-city"
                    type="text"
                    className="dash-input"
                    value={city}
                    onChange={(e) => setCity(e.target.value)}
                    placeholder="Phnom Penh"
                    maxLength={15}
                    aria-invalid={cityError !== null}
                  />
                  {cityError ? (
                    <div className="dash-field-error">{cityError}</div>
                  ) : (
                    <div className="dash-hint">
                      Up to 15 characters. It appears in the stores export.
                    </div>
                  )}
                </div>
              </div>

              <div className="dash-field">
                <label htmlFor="ss-email">Support email</label>
                <input
                  id="ss-email"
                  type="email"
                  className="dash-input"
                  value={supportEmail}
                  onChange={(e) => setSupportEmail(e.target.value)}
                  placeholder="store@example.com"
                />
              </div>

              <div className="dash-field">
                <label>Store ID</label>
                {settings?.id ? (
                  <CopyField value={settings.id} />
                ) : (
                  <code className="dash-code-mono">{publicId}</code>
                )}
                <div className="dash-hint">
                  Pass this as <code>store=</code> when creating a payment.
                </div>
              </div>

              <div className="dash-field">
                <label htmlFor="ss-external-id">
                  Merchant ID{" "}
                  <span className="dash-badge dash-badge-muted">optional</span>
                </label>
                <input
                  id="ss-external-id"
                  type="text"
                  className="dash-input"
                  value={externalId}
                  onChange={(e) => setExternalId(e.target.value)}
                  placeholder="e.g. shop-42"
                  maxLength={255}
                />
                <div className="dash-hint">
                  Your own identifier for this store. Pass it as{" "}
                  <code>merchant=</code> instead of the store ID. Changing or
                  clearing it breaks any integration still sending the old value.
                </div>
              </div>

              {brandingLocked && (
                <div className="dash-hint">
                  Brand color, logo, and custom CSS are white-label options that
                  this account does not have enabled. Contact ChmabaPay to turn
                  them on.
                </div>
              )}

              <div className="dash-form-row">
                <div className="dash-field">
                  <label htmlFor="ss-brand">Brand color (hex)</label>
                  <input
                    id="ss-brand"
                    type="text"
                    className="dash-input"
                    value={brandColor}
                    onChange={(e) => setBrandColor(e.target.value)}
                    placeholder="#6957F5"
                    disabled={brandingLocked}
                  />
                  <div className="dash-hint">
                    Used on receipts and checkout pages.
                  </div>
                </div>
                <div className="dash-field">
                  <label htmlFor="ss-success">Success redirect URL</label>
                  <input
                    id="ss-success"
                    type="url"
                    className="dash-input"
                    value={successRedirect}
                    onChange={(e) => setSuccessRedirect(e.target.value)}
                    placeholder="https://your-app.com/payment/success"
                  />
                  <div className="dash-hint">
                    Customer is sent here after a successful payment.
                  </div>
                </div>
              </div>

              <div className="dash-field">
                <label htmlFor="ss-failure">Failure redirect URL</label>
                <input
                  id="ss-failure"
                  type="url"
                  className="dash-input"
                  value={failureRedirect}
                  onChange={(e) => setFailureRedirect(e.target.value)}
                  placeholder="https://your-app.com/payment/failed"
                />
                <div className="dash-hint">
                  Customer is sent here after an expired or failed payment.
                </div>
              </div>

              <div className="dash-field">
                <label htmlFor="ss-logo">Logo image URL</label>
                <input
                  id="ss-logo"
                  type="url"
                  className="dash-input"
                  value={logoImageUrl}
                  onChange={(e) => setLogoImageUrl(e.target.value)}
                  placeholder="https://your-app.com/logo.png"
                  disabled={brandingLocked}
                />
                <div className="dash-hint">
                  Shown on the hosted checkout page and receipts.
                </div>
              </div>

              <div className="dash-field">
                <label htmlFor="ss-whitelabel-css">Custom checkout CSS</label>
                <textarea
                  id="ss-whitelabel-css"
                  className="dash-textarea"
                  value={whitelabelCss}
                  onChange={(e) => setWhitelabelCss(e.target.value)}
                  placeholder=".checkout { background: #0f172a; }"
                  disabled={brandingLocked}
                />
                <div className="dash-hint">
                  Injected into the hosted checkout page for this store.
                </div>
              </div>

              <div>
                <button
                  type="submit"
                  className="dash-btn dash-btn-primary"
                  disabled={storeSaving || !storeFormValid}
                >
                  {storeSaving ? "Saving…" : "Save store"}
                </button>
              </div>
            </form>
          </div>

          <div className="dash-panel">
            <div className="dash-panel-title">
              Payment link{" "}
              {storeStatus === "active" ? (
                <span className="dash-pill dash-pill-paid">active</span>
              ) : storeStatus === "draft" ? (
                <span className="dash-pill dash-pill-expired">draft</span>
              ) : storeStatus === "disabled" ? (
                <span className="dash-pill dash-pill-failed">disabled</span>
              ) : null}
            </div>
            <form className="dash-form" onSubmit={handlePaymentLinkSave}>
              {plSuccess && (
                <div className="dash-form-alert dash-form-alert-success">
                  {plSuccess}
                </div>
              )}
              {plError && (
                <div className="dash-form-alert dash-form-alert-error">
                  {plError}
                </div>
              )}

              {paywayUnsupported && (
                <div className="dash-warn">
                  <strong>Destination no longer supported.</strong> This store
                  uses a Bakong account destination, which is no longer
                  supported. Paste an ABA PayWay link below to replace it.
                </div>
              )}

              {anyLinkUnconfirmed && !paywayUnsupported && (
                <div className="dash-warn">
                  <strong>ABA PayWay has not confirmed this link.</strong> We
                  could not check it when it was saved, so the store reads as a
                  draft until one check succeeds. It still takes payments — use{" "}
                  <em>Re-check link</em> below when ABA is reachable again.
                </div>
              )}

              <div className="dash-form-row">
                <div className="dash-field">
                  <label htmlFor="ss-payway-link-usd">
                    USD link{" "}
                    {usdVerification === "verified" && (
                      <span className="dash-pill dash-pill-paid">confirmed</span>
                    )}
                    {usdVerification === "unverified" && (
                      <span className="dash-pill dash-pill-expired">
                        not confirmed
                      </span>
                    )}
                  </label>
                  <input
                    id="ss-payway-link-usd"
                    type="url"
                    className="dash-input"
                    value={usdLink}
                    onChange={(e) => setUsdLink(e.target.value)}
                    placeholder="https://link.payway.com.kh/ABAPAY…"
                  />
                  {usdStored && !paywayUnsupported && (
                    <div className="dash-hint">
                      Saved on the store.{" "}
                      <button
                        type="button"
                        className="dash-link-btn"
                        onClick={() => handleRemoveLink("USD")}
                        disabled={removingCurrency === "USD"}
                      >
                        {removingCurrency === "USD"
                          ? "Removing…"
                          : "Remove this link"}
                      </button>
                    </div>
                  )}
                </div>
                <div className="dash-field">
                  <label htmlFor="ss-payway-merchant-usd">
                    USD merchant name{" "}
                    <span className="dash-badge dash-badge-muted">optional</span>
                  </label>
                  <input
                    id="ss-payway-merchant-usd"
                    type="text"
                    className="dash-input"
                    value={usdMerchantName}
                    onChange={(e) => setUsdMerchantName(e.target.value)}
                    placeholder="Shown to the payer in their bank app"
                  />
                </div>
              </div>

              {(khrEnabled || khrLink) && (
                <>
                  <div className="dash-form-row">
                    <div className="dash-field">
                      <label htmlFor="ss-payway-link-khr">
                        KHR link{" "}
                        {khrVerification === "verified" ? (
                          <span className="dash-pill dash-pill-paid">
                            confirmed
                          </span>
                        ) : khrVerification === "unverified" ? (
                          <span className="dash-pill dash-pill-expired">
                            not confirmed
                          </span>
                        ) : (
                          <span className="dash-badge dash-badge-muted">
                            optional
                          </span>
                        )}
                      </label>
                      <input
                        id="ss-payway-link-khr"
                        type="url"
                        className="dash-input"
                        value={khrLink}
                        onChange={(e) => setKhrLink(e.target.value)}
                        placeholder="https://link.payway.com.kh/ABAPAY…"
                      />
                      {khrStored && !paywayUnsupported && (
                        <div className="dash-hint">
                          Saved on the store.{" "}
                          <button
                            type="button"
                            className="dash-link-btn"
                            onClick={() => handleRemoveLink("KHR")}
                            disabled={removingCurrency === "KHR"}
                          >
                            {removingCurrency === "KHR"
                              ? "Removing…"
                              : "Remove this link"}
                          </button>
                        </div>
                      )}
                    </div>
                    <div className="dash-field">
                      <label htmlFor="ss-payway-merchant-khr">
                        KHR merchant name{" "}
                        <span className="dash-badge dash-badge-muted">optional</span>
                      </label>
                      <input
                        id="ss-payway-merchant-khr"
                        type="text"
                        className="dash-input"
                        value={khrMerchantName}
                        onChange={(e) => setKhrMerchantName(e.target.value)}
                        placeholder="Shown to the payer in their bank app"
                      />
                    </div>
                  </div>
                  <div className="dash-hint">
                    A riel link, so this store can be charged in riel as well as
                    dollars. ABA fixes a link&rsquo;s currency when the link is created.
                  </div>
                </>
              )}

              <div className="dash-hint">
                ABA PayWay is the only supported payment destination. Payments are
                created in the currency of the link they use.
              </div>

              {hasStoredLink && (
                <div>
                  <button
                    type="button"
                    className="dash-btn dash-btn-secondary"
                    onClick={handleVerifyLink}
                    disabled={verifying || linksEditedSinceCheck}
                  >
                    {verifying ? "Checking…" : "Re-check link"}
                  </button>
                  {(linksEditedSinceCheck || anyLinkUnconfirmed) && (
                    <div className="dash-hint">
                      {linksEditedSinceCheck
                        ? "Save your link changes first — the check runs against the link already on the store."
                        : "Ask ABA PayWay to confirm the link already saved. A store stays a draft until one check succeeds, and this is that check."}
                    </div>
                  )}
                </div>
              )}

              <div>
                <button
                  type="submit"
                  className="dash-btn dash-btn-primary"
                  disabled={plSaving}
                >
                  {plSaving ? "Saving…" : "Save changes"}
                </button>
              </div>
            </form>
          </div>

          <div className="dash-panel">
            <div className="dash-panel-title">Telegram notifications</div>
            <form className="dash-form" onSubmit={handleTelegramSave}>
              {tgSuccess && (
                <div className="dash-form-alert dash-form-alert-success">
                  {tgSuccess}
                </div>
              )}
              {tgError && (
                <div className="dash-form-alert dash-form-alert-error">
                  {tgError}
                </div>
              )}

              <div className="dash-hint">
                <ul className="dash-list-bulleted">
                  <li>
                    Add <code>@ChmabaPayBot</code> to your Telegram
                    group.
                  </li>
                  <li>
                    The bot immediately replies in the group with that
                    group&apos;s chat ID. To see it again later, send{" "}
                    <code>/id @ChmabaPayBot</code> in the group — the bot
                    only sees messages addressed to it.
                  </li>
                  <li>Paste the chat ID below and save.</li>
                </ul>
                Leave empty to turn notifications off. You will receive a
                Telegram message in your team&apos;s Telegram group every
                time this store takes a payment.
              </div>

              <div className="dash-field">
                <label htmlFor="ss-tgchat">Chat ID</label>
                <input
                  id="ss-tgchat"
                  type="text"
                  className="dash-input"
                  value={telegramChatId}
                  onChange={(e) => setTelegramChatId(e.target.value)}
                  placeholder="-1001234567890"
                />
              </div>

              {tgTestResult && (
                <div
                  className={
                    tgTestResult.startsWith("Test sent")
                      ? "dash-form-alert dash-form-alert-success"
                      : "dash-form-alert dash-form-alert-error"
                  }
                >
                  {tgTestResult}
                </div>
              )}

              <div className="dash-toolbar">
                <div />
                <div className="dash-toolbar-filters">
                  <button
                    type="button"
                    className="dash-btn dash-btn-secondary"
                    onClick={handleSendTestTelegram}
                    disabled={tgTestSending || !telegramChatId}
                  >
                    {tgTestSending ? "Sending…" : "Send test"}
                  </button>
                  <button
                    type="submit"
                    className="dash-btn dash-btn-primary"
                    disabled={tgSaving}
                  >
                    {tgSaving ? "Saving…" : "Save"}
                  </button>
                </div>
              </div>
            </form>
          </div>
        </>
      )}
    </div>
  );
}

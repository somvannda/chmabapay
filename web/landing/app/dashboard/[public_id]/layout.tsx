"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";

type StoreLinkInfo = {
  link_type?: string | null;
  currency?: string | null;
  // The last answer from ABA PayWay. A link is checked once, when it is written, so
  // this can stay `unverified` on a store that is otherwise perfectly configured.
  verification?: string | null;
  [k: string]: unknown;
};

type StoreInfo = {
  id: string;
  name: string;
  status?: string;
  // The platform's billing hold, orthogonal to `status`: a held store can still read
  // `active` and refuse every payment.
  billing_suspended_at?: string | null;
  link?: StoreLinkInfo | null;
  links?: StoreLinkInfo[] | null;
  [k: string]: unknown;
};

const STATUS_PILL: Record<string, string> = {
  active: "dash-pill dash-pill-paid",
  draft: "dash-pill dash-pill-pending",
  link_pending: "dash-pill dash-pill-scanned",
  disabled: "dash-pill dash-pill-failed",
};

const STORE_TABS = [
  { key: "overview", href: "", label: "Overview" },
  { key: "payments", href: "/payments", label: "Payments" },
  { key: "settings", href: "/settings", label: "Settings" },
] as const;

function activeTabFromPath(pathname: string, base: string): string {
  const rest = (pathname || "").slice(base.length) || "/";
  if (rest === "/" || rest === "") return "overview";
  if (rest.startsWith("/payments")) return "payments";
  if (rest.startsWith("/settings")) return "settings";
  return "overview";
}

export default function StoreScopedLayout({
  params,
  children,
}: {
  params: { public_id: string };
  children: React.ReactNode;
}) {
  const publicId = params.public_id;
  const basePath = `/dashboard/${publicId}`;
  const pathname = usePathname() || basePath;

  const [storeLoading, setStoreLoading] = useState(true);
  const [store, setStore] = useState<StoreInfo | null>(null);
  const [stores, setStores] = useState<StoreInfo[]>([]);
  const [storesError, setStoresError] = useState(false);
  const [switcherOpen, setSwitcherOpen] = useState(false);
  const switcherRef = useRef<HTMLDivElement | null>(null);

  const activeTab = useMemo(
    () => activeTabFromPath(pathname, basePath),
    [pathname, basePath],
  );

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await fetch(`/api/v1/stores/${publicId}`, {
          credentials: "include",
        });
        if (res.ok) {
          const data = await res.json();
          if (alive) setStore(data as StoreInfo);
        }
      } catch {
      } finally {
        if (alive) setStoreLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
    // `pathname` too: the status can change on one tab (a re-check in Settings is what
    // promotes a draft store) and the banner lives in this layout, which would
    // otherwise keep describing the store as it was when the page first loaded.
  }, [publicId, pathname]);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await fetch("/api/v1/stores", { credentials: "include" });
        // A failed read used to leave `stores` empty, which the switcher then read as
        // "No other stores" — a claim it cannot make from a request that did not answer.
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json().catch(() => ({}));
        const items: StoreInfo[] = Array.isArray(data)
          ? data
          : Array.isArray(data?.items)
            ? data.items
            : Array.isArray(data?.data)
              ? data.data
              : [];
        if (alive) setStores(items);
      } catch {
        if (alive) setStoresError(true);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (!switcherOpen) return;
    const handler = (e: MouseEvent) => {
      if (switcherRef.current && !switcherRef.current.contains(e.target as Node)) {
        setSwitcherOpen(false);
      }
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [switcherOpen]);

  const storeName = store?.name || "Store";
  const status = (store?.status || "").toLowerCase();

  /**
   * Why this store cannot take money, in the merchant's words.
   *
   * A `draft` badge alone tells them nothing actionable, which is how a store with a
   * good link sits behind a DRAFT pill for weeks: the link is checked once, when it is
   * saved, and a check that ABA could not complete leaves `unverified` behind. This
   * banner is the same explanation the settings panel gives, placed where a merchant
   * actually lands — the store's own page — so the next step is one click.
   */
  const links = store?.links ?? (store?.link ? [store.link] : []);
  const linkIsLegacy = links.some((link) => link.link_type === "bakong_id");
  const unconfirmed = links.filter((link) => link.verification === "unverified");
  // On Settings the payment-link panel says all of this already, next to the button
  // that acts on it. Repeating it here would put two warning boxes on one screen and
  // leave the merchant choosing between them.
  const showBanner = activeTab !== "settings";
  const banner =
    status === "disabled"
      ? {
          title: "This store is disabled.",
          body: "Its payment links, API keys and webhooks are refusing. Enable it from the stores list when you want it live again.",
          href: "/dashboard/stores",
          cta: "Back to stores",
        }
      : store?.billing_suspended_at
        ? {
            title: "This store is on hold for billing.",
            body: "Your plan covers fewer stores than this account has, so this one is paused until the invoice is settled or you pick the stores that stay live. Nothing has been deleted.",
            href: "/dashboard/billing",
            cta: "Resolve on billing",
          }
        : status === "draft"
          ? links.length === 0
            ? {
                title: "This store has no payment link yet.",
                body: "A store needs an ABA PayWay link before it can mint a code. Add yours and the store goes live.",
                href: `${basePath}/settings`,
                cta: "Add your ABA PayWay link",
              }
            : linkIsLegacy
              ? {
                  title: "This store's destination is no longer supported.",
                  body: "It points at a Bakong account, which this platform no longer pays out to. Replace it with an ABA PayWay link and the store goes live.",
                  href: `${basePath}/settings`,
                  cta: "Replace the destination",
                }
              : unconfirmed.length > 0
                ? {
                    title: "ABA PayWay has not confirmed the payment link.",
                    body: "The store stays a draft until one check succeeds — it still takes payments meanwhile. We re-check it automatically, and you can ask now with Re-check link in Settings.",
                    href: `${basePath}/settings`,
                    cta: "Finish setup",
                  }
                : {
                    title: "This store is a draft.",
                    body: "No destination is confirmed yet. Check the payment link in Settings.",
                    href: `${basePath}/settings`,
                    cta: "Open settings",
                  }
          : null;

  return (
    <div className="cp-store">
      <div className="cp-store-bar">
        <div className="cp-switcher" ref={switcherRef}>
          <button
            type="button"
            className="cp-switcher-btn"
            onClick={() => setSwitcherOpen((v) => !v)}
            aria-expanded={switcherOpen}
            aria-haspopup="menu"
          >
            <span className="cp-switcher-eyebrow">Store</span>
            <span className="cp-switcher-name" title={storeName}>
              {storeLoading ? "Loading…" : storeName}
            </span>
            <svg
              className="cp-switcher-caret"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
              aria-hidden="true"
            >
              <path d="m6 9 6 6 6-6" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </button>
          {switcherOpen && (
            <div className="cp-switcher-menu" role="menu">
              {storesError ? (
                <div className="cp-switcher-empty">
                  Could not load your other stores.
                </div>
              ) : stores.length === 0 ? (
                <div className="cp-switcher-empty">No other stores</div>
              ) : (
                stores.map((s) => {
                  const isCurrent = s.id === publicId;
                  return (
                    <Link
                      key={s.id}
                      href={`/dashboard/${s.id}`}
                      role="menuitem"
                      className={`cp-switcher-item${
                        isCurrent ? " cp-switcher-item-active" : ""
                      }`}
                      onClick={() => setSwitcherOpen(false)}
                    >
                      <span className="cp-switcher-item-name">
                        {s.name || `Store #${s.id}`}
                      </span>
                      {isCurrent && (
                        <span className="cp-switcher-item-tick" aria-hidden="true">
                          ✓
                        </span>
                      )}
                    </Link>
                  );
                })
              )}
            </div>
          )}
        </div>
        {status && (
          <span className={STATUS_PILL[status] || "dash-pill dash-pill-pending"}>
            {status.replace("_", " ")}
          </span>
        )}
      </div>

      {banner && showBanner && (
        <div className="dash-warn">
          <strong>{banner.title}</strong> {banner.body}
          <div className="dash-warn-cta-row">
            <Link
              className="dash-btn dash-btn-secondary dash-btn-sm"
              href={banner.href}
            >
              {banner.cta}
            </Link>
          </div>
        </div>
      )}

      <nav className="cp-tabs" aria-label="Store sections">
        {STORE_TABS.map((tab) => {
          const isActive = activeTab === tab.key;
          return (
            <Link
              key={tab.key}
              href={`${basePath}${tab.href}`}
              className={`cp-tab${isActive ? " cp-tab-active" : ""}`}
              aria-current={isActive ? "page" : undefined}
            >
              {tab.label}
            </Link>
          );
        })}
      </nav>

      {children}
    </div>
  );
}

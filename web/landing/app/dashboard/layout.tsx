"use client";

import { useEffect, useState } from "react";

import type { BillingNoticePayload } from "@/components/portal/BillingNotice";
import { DashboardShell } from "@/components/portal/DashboardShell";
import type { WebhookHealth } from "@/components/portal/WebhookHealth";
import { termsAccepted, useSession } from "@/components/portal/useSession";

type SubscriptionInfo = {
  subscription?: {
    status?: string;
    next_billing_at?: string | null;
    trial_ends_at?: string | null;
  } | null;
  plan?: {
    name?: string;
    code?: string;
    base_payments_included?: number;
  } | string | null;
  next_billing_at?: string | null;
  // The server's quota counter, counted on `paid_at` — the same rows the 402 gate reads.
  payments_used_this_month?: number | null;
  // A cheaper plan waiting for the current paid window to end.
  scheduled_plan?: { name?: string; code?: string } | null;
  scheduled_change_at?: string | null;
  [k: string]: unknown;
};

function formatDateShort(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function planFromSubscription(sub: SubscriptionInfo | null): {
  name: string;
  code: string;
} {
  const p = sub?.plan;
  if (typeof p === "object" && p !== null) {
    return { name: p.name || "Free", code: (p.code || "free").toLowerCase() };
  }
  if (typeof p === "string" && p) {
    return { name: p, code: p.toLowerCase() };
  }
  return { name: "Free", code: "free" };
}

function firstOfNextMonthIso(): string {
  const d = new Date();
  d.setMonth(d.getMonth() + 1);
  d.setDate(1);
  d.setHours(0, 0, 0, 0);
  return d.toISOString();
}

export default function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const { loading, profile, error, refresh } = useSession();

  const [planName, setPlanName] = useState("Free plan");
  const [planCode, setPlanCode] = useState("free");
  const [used, setUsed] = useState(0);
  const [limit, setLimit] = useState(3000);
  const [resetsLabel, setResetsLabel] = useState("");
  const [scheduledChangeLabel, setScheduledChangeLabel] = useState<string | null>(
    null,
  );
  const [planLoaded, setPlanLoaded] = useState(false);
  const [signoutLoading, setSignoutLoading] = useState(false);
  const [acceptingTerms, setAcceptingTerms] = useState(false);
  const [termsError, setTermsError] = useState<string | null>(null);
  const [notice, setNotice] = useState<BillingNoticePayload | null>(null);
  const [webhookHealth, setWebhookHealth] = useState<WebhookHealth | null>(null);

  useEffect(() => {
    document.body.classList.add("dash-hide-landing-chrome");
    return () => {
      document.body.classList.remove("dash-hide-landing-chrome");
    };
  }, []);

  useEffect(() => {
    let alive = true;

    const loadPlan = async () => {
      try {
        const subRes = await fetch("/api/v1/billing/subscription", {
          credentials: "include",
        });
        if (subRes.ok && subRes.status !== 501) {
          const sub = (await subRes.json().catch(() => null)) as SubscriptionInfo | null;
          if (!alive || !sub) return;
          const plan = planFromSubscription(sub);
          const planObj =
            typeof sub.plan === "object" && sub.plan !== null ? sub.plan : null;
          setPlanName(`${plan.name} plan`);
          setPlanCode(plan.code);
          // No plan object means no allowance to draw. The old `?? 100` fallback invented a
          // 100-payment quota for an account the API had just said has no plan, so the
          // sidebar could read "5 / 100" while the billing page (correctly) showed no bar.
          setLimit(planObj?.base_payments_included ?? 0);
          if (typeof sub.payments_used_this_month === "number") {
            setUsed(sub.payments_used_this_month);
          }
          setScheduledChangeLabel(
            sub.scheduled_plan?.name && sub.scheduled_change_at
              ? `${sub.scheduled_plan.name} on ${formatDateShort(sub.scheduled_change_at)}`
              : null,
          );
          // The quota counts paid payments per *calendar month* (the count is read
          // from the start of this month), so it resets on the 1st. The label used
          // to show the plan's billing renewal date instead, which read as if the
          // counter reset then — a different number from what the count honours.
          setResetsLabel(formatDateShort(firstOfNextMonthIso()));
        }
      } catch {
      }

      // The billing notice. Fetched here rather than in the shell, so it rides the same refresh
      // event as the plan card — a merchant who pays sees the warning clear without a reload.
      try {
        const noticeRes = await fetch("/api/v1/billing/notices", {
          credentials: "include",
        });
        // Silent on failure, like the reads above: a banner is an extra, and blanking the shell
        // because one optional read failed would be a worse bug than a missing warning. The
        // billing page still lists every invoice with its own due date.
        if (noticeRes.ok) {
          const data = (await noticeRes.json().catch(() => null)) as {
            notices?: BillingNoticePayload[];
          } | null;
          if (alive) setNotice(data?.notices?.[0] ?? null);
        }
      } catch {
      }

      if (alive) setPlanLoaded(true);
    };

    void loadPlan();

    // The billing page fires this after a plan change so the sidebar card
    // reflects the new plan without a full page reload.
    const onPlanChanged = () => {
      void loadPlan();
    };
    window.addEventListener("chmabapay:plan-changed", onPlanChanged);

    return () => {
      alive = false;
      window.removeEventListener("chmabapay:plan-changed", onPlanChanged);
    };
  }, []);

  // Webhook delivery health drives both the sidebar badge and the dashboard banner.
  // Fetched here rather than in the shell so the Webhooks page's own reads and the
  // shell's badge refresh through one event, and a failed optional read leaves the
  // shell alone rather than blanking it.
  useEffect(() => {
    let alive = true;

    const loadWebhookHealth = async () => {
      try {
        const res = await fetch("/api/v1/webhooks/health", {
          credentials: "include",
        });
        if (!res.ok) return;
        const data = (await res.json().catch(() => null)) as WebhookHealth | null;
        if (alive && data) setWebhookHealth(data);
      } catch {
      }
    };

    void loadWebhookHealth();
    const onWebhooksChanged = () => {
      void loadWebhookHealth();
    };
    window.addEventListener("chmabapay:webhooks-changed", onWebhooksChanged);

    return () => {
      alive = false;
      window.removeEventListener("chmabapay:webhooks-changed", onWebhooksChanged);
    };
  }, []);

  async function handleSignOut() {
    if (signoutLoading) return;
    setSignoutLoading(true);
    try {
      const res = await fetch("/auth/signout", {
        method: "POST",
        credentials: "include",
      });
      if (res.ok || res.status === 302 || res.status === 303) {
        window.location.href = "/";
        return;
      }
    } catch {
    }
    // There is no `/auth/logout`: the only sign-out route is the POST above, and the
    // old fallback here asked for a URL that never existed. If the call failed we
    // still leave the dashboard — the session cookie may already be gone, and
    // stranding the user on a shell they cannot sign out of is the worse outcome.
    window.location.href = "/";
  }

  async function handleAcceptTerms() {
    if (acceptingTerms) return;
    const version = profile?.terms_required_version;
    if (!version) return;
    setAcceptingTerms(true);
    setTermsError(null);
    try {
      const res = await fetch("/api/v1/me/terms", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        // The version this page actually displayed, echoed back. The server
        // refuses a stale one with 409 rather than recording agreement to text
        // the merchant never saw — which is why the version is read from the
        // profile and not written into this file.
        body: JSON.stringify({ version }),
      });
      if (!res.ok) {
        setTermsError(
          res.status === 409
            ? "The terms were updated while this page was open. Reload to see the current version."
            : "That didn't save. Please try again.",
        );
        return;
      }
      refresh();
    } catch {
      setTermsError("That didn't save. Please try again.");
    } finally {
      setAcceptingTerms(false);
    }
  }

  if (loading) {
    return (
      <div className="cp-gate">
        <div className="cp-gate-card">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img className="cp-gate-mark" src="/logo.svg" alt="" width={40} height={40} />
          <div className="cp-gate-title">Loading your workspace…</div>
        </div>
      </div>
    );
  }

  if (error || !profile) {
    const nextParam =
      typeof window !== "undefined"
        ? encodeURIComponent(window.location.pathname + window.location.search)
        : "";
    const signInHref = `/user/google/auth/login?next=${nextParam}`;
    return (
      <div className="cp-gate">
        <div className="cp-gate-card">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img className="cp-gate-mark" src="/logo.svg" alt="" width={40} height={40} />
          <div className="cp-gate-title">You&apos;re signed out</div>
          <p className="cp-gate-text">
            {error || "Sign in to open your ChmabaPay workspace."}
          </p>
          <a className="dash-btn dash-btn-primary" href={signInHref}>
            Sign in with Google
          </a>
        </div>
      </div>
    );
  }

  // The merchant agreement is a precondition of using the workspace, not a
  // checkbox buried in settings: nothing here renders until the published version
  // has been accepted. The server enforces the same rule at the API-key
  // chokepoint, so this screen cannot be bypassed by calling the API directly.
  if (!termsAccepted(profile)) {
    return (
      <div className="cp-gate">
        <div className="cp-gate-card">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img className="cp-gate-mark" src="/logo.svg" alt="" width={40} height={40} />
          <div className="cp-gate-title">One thing before you start</div>
          <p className="cp-gate-text">
            ChmabaPay generates payment codes and tells you whether they were paid. It
            never holds or moves your money — payments go straight to your own ABA
            PayWay account.
          </p>
          <p className="cp-gate-text">
            Accept the Terms of Service to open your workspace.
          </p>
          {termsError ? <p className="cp-gate-text">{termsError}</p> : null}
          <button
            type="button"
            className="dash-btn dash-btn-primary"
            onClick={handleAcceptTerms}
            disabled={acceptingTerms}
          >
            {acceptingTerms ? "Saving…" : "Accept and continue"}
          </button>
          <a className="dash-btn" href="/terms" target="_blank" rel="noreferrer">
            Read the Terms of Service
          </a>
        </div>
      </div>
    );
  }

  return (
    <DashboardShell
      profile={profile}
      planName={planName}
      planCode={planCode}
      used={used}
      limit={limit}
      resetsLabel={resetsLabel}
      scheduledChangeLabel={scheduledChangeLabel}
      planLoaded={planLoaded}
      onSignOut={handleSignOut}
      signoutLoading={signoutLoading}
      notice={notice}
      webhookHealth={webhookHealth}
      // The server's own state, not a guess from the notice: `restricted` is what the API
      // refuses writes for, and the UI should follow exactly that line.
      readOnly={profile.status === "restricted"}
    >
      {children}
    </DashboardShell>
  );
}

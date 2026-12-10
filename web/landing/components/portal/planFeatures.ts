/**
 * The bullet list shown on a plan card, shared by the public pricing page and the
 * dashboard's plan comparison.
 *
 * A bullet is a claim about what *this* tier adds, so capabilities every plan has must not
 * appear in the list. "CSV reports export" was the original case (launch-gap-closure spec,
 * D6) and "Webhook signing" is the same shape. Admin copy can still contain those lines
 * from before the rule — the seeder never overwrites saved copy — so they are filtered
 * here, at render time, and stated once as shared copy.
 *
 * Plans with no copy at all fall back to their numeric caps, so a freshly created plan is
 * never a blank card.
 */

export type PlanFeature = { label: string; on: boolean };

export type PlanFeatureSource = {
  features?: string[] | null;
  base_payments_included: number;
  max_stores: number | null;
  max_keys_per_account: number;
  priority_support: boolean;
};

const nf = new Intl.NumberFormat("en-US");

export function isUniversalFeature(label: string): boolean {
  const key = label.trim().toLowerCase();
  return key === "csv reports export" || key === "csv export" || key === "webhook signing";
}

export function planFeatures(plan: PlanFeatureSource): PlanFeature[] {
  const fromCopy = (plan.features ?? []).filter((label) => !isUniversalFeature(label));
  if (fromCopy.length > 0) {
    return fromCopy.map((label) => ({ label, on: true }));
  }

  const rows: PlanFeature[] = [
    { label: `${nf.format(plan.base_payments_included)} payments / month`, on: true },
  ];

  rows.push({
    label:
      plan.max_stores === null
        ? "Unlimited stores"
        : plan.max_stores === 1
          ? "1 store"
          : `Up to ${plan.max_stores} stores`,
    on: true,
  });

  rows.push({
    label: `${plan.max_keys_per_account} API key${
      plan.max_keys_per_account === 1 ? "" : "s"
    }`,
    on: true,
  });

  // Webhook signing and CSV export are deliberately absent: every plan has them, and the
  // shared line under the cards says so once.
  rows.push({ label: "Priority support", on: plan.priority_support });

  return rows;
}

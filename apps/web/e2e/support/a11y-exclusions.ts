/**
 * Registry of documented third-party widget exclusions for automated axe-core scans.
 *
 * INVARIANT: Product UI selectors MUST NEVER be added here. Only third-party
 * externally owned widgets that cannot be remediated in this repository may be
 * listed, with explicit owner, reason, and routeScope metadata.
 */

export interface A11yExclusion {
  readonly selector: string;
  readonly owner: string;
  readonly reason: string;
  readonly routeScope: readonly string[];
}

/**
 * Phase A baseline verified that `/sign-in` passes WCAG 2.1 AA with 0 serious/critical
 * violations even with the Clerk widget included, so this list is intentionally empty.
 * If an external Clerk update introduces an unfixable third-party DOM issue, document it here.
 */
export const DOCUMENTED_A11Y_EXCLUSIONS: readonly A11yExclusion[] = [];

export function getExclusionsForUrl(pathname: string): A11yExclusion[] {
  return DOCUMENTED_A11Y_EXCLUSIONS.filter((entry) =>
    entry.routeScope.some((prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`))
  );
}

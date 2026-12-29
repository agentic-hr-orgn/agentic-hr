import AxeBuilder from "@axe-core/playwright";
import { test, type Page } from "@playwright/test";
import { getExclusionsForUrl } from "./a11y-exclusions";

const WCAG_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"];

export interface A11yScanOptions {
  /** Override theme label for clearer failure diagnostics; defaults to reading html[data-theme]. */
  theme?: "light" | "dark";
}

function resolvePathname(rawUrl: string): string {
  try {
    return new URL(rawUrl).pathname;
  } catch {
    return rawUrl || "/";
  }
}

/**
 * Executes an automated WCAG 2.0/2.1 Level A + AA axe-core audit against `page`.
 * - ZERO disabled rules.
 * - Fails on ANY `serious` or `critical` violation with rule id, impact, help URL, and first 3 node targets.
 * - Records `moderate` and `minor` items as non-failing Playwright test annotations.
 */
export async function expectNoSeriousA11yViolations(
  page: Page,
  label: string,
  options: A11yScanOptions = {}
): Promise<void> {
  const detectedTheme =
    options.theme ??
    (await page
      .evaluate(() =>
        document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light"
      )
      .catch(() => "light"));

  const pathname = resolvePathname(page.url());
  const exclusions = getExclusionsForUrl(pathname);

  let builder = new AxeBuilder({ page }).withTags(WCAG_TAGS);
  for (const item of exclusions) {
    builder = builder.exclude(item.selector);
  }

  // Wait briefly for finite CSS transitions (e.g. transition-colors) to settle before measuring contrast.
  await page
    .evaluate(
      () =>
        new Promise<void>((resolve) => {
          const anims = document
            .getAnimations()
            .filter(
              (a) => a.playState === "running" && a.effect?.getTiming().iterations !== Infinity
            );
          if (anims.length === 0) {
            resolve();
            return;
          }
          const timer = window.setTimeout(resolve, 350);
          void Promise.allSettled(anims.map((a) => a.finished)).finally(() => {
            window.clearTimeout(timer);
            resolve();
          });
        })
    )
    .catch(() => {});

  const results = await builder.analyze();

  const seriousOrCritical = results.violations.filter(
    (v) => v.impact === "serious" || v.impact === "critical"
  );
  const moderateOrMinor = results.violations.filter(
    (v) => v.impact === "moderate" || v.impact === "minor"
  );

  for (const item of moderateOrMinor) {
    test.info().annotations.push({
      type: `a11y-${item.impact}`,
      description: `[${detectedTheme}] ${label}: ${item.id} (${item.nodes.length} node(s)) ${item.helpUrl}`,
    });
  }

  if (seriousOrCritical.length > 0) {
    const details = seriousOrCritical.map((violation) => {
      const sampleTargets = violation.nodes
        .slice(0, 3)
        .map((node) => `      - target: ${JSON.stringify(node.target)}`)
        .join("\n");
      return [
        `  * ${violation.id} [impact=${violation.impact}, nodes=${violation.nodes.length}]`,
        `    help: ${violation.help}`,
        `    helpUrl: ${violation.helpUrl}`,
        sampleTargets,
      ].join("\n");
    });

    throw new Error(
      `WCAG 2.1 AA axe-core violation(s) in [${detectedTheme}] "${label}" (${pathname}):\n${details.join("\n")}`
    );
  }
}

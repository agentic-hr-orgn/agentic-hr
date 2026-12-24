const URDU_ARABIC_SCRIPT_RE = /[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]/;

/**
 * Classifies text containing Arabic/Urdu Unicode script characters as `"ur"`,
 * otherwise `"en"`.
 */
export function detectScriptLang(text: string | null | undefined): "ur" | "en" {
  if (!text) return "en";
  return URDU_ARABIC_SCRIPT_RE.test(text) ? "ur" : "en";
}

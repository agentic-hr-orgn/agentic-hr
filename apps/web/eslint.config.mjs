import nextConfig from "eslint-config-next";

const eslintConfig = [
  ...nextConfig,
  {
    rules: {
      "react-hooks/set-state-in-effect": "off",
    },
  },
  {
    files: ["src/**/*.{ts,tsx}"],
    ignores: ["src/lib/theme-constants.ts"],
    rules: {
      "no-restricted-syntax": [
        "error",
        {
          selector: "Literal[value=/\\[#[0-9a-fA-F]{3,8}\\]/]",
          message:
            "Hardcoded arbitrary hex color class is forbidden. Use semantic HSL design tokens.",
        },
        {
          selector: "TemplateElement[value.raw=/\\[#[0-9a-fA-F]{3,8}\\]/]",
          message:
            "Hardcoded arbitrary hex color class is forbidden. Use semantic HSL design tokens.",
        },
        {
          selector:
            "Literal[value=/\\b(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|ring(?:-offset)?|from|to|via|divide|fill|stroke|outline|placeholder|accent)-(?:slate|gray|zinc|neutral|stone|red|green|emerald|amber|yellow|lime|orange|blue|indigo|violet|purple|fuchsia|pink|rose|sky|cyan|teal)-\\d{2,3}(?:\\/\\d{1,3})?\\b/]",
          message: "Raw Tailwind palette shade class is forbidden. Use semantic HSL design tokens.",
        },
        {
          selector:
            "TemplateElement[value.raw=/\\b(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|ring(?:-offset)?|from|to|via|divide|fill|stroke|outline|placeholder|accent)-(?:slate|gray|zinc|neutral|stone|red|green|emerald|amber|yellow|lime|orange|blue|indigo|violet|purple|fuchsia|pink|rose|sky|cyan|teal)-\\d{2,3}(?:\\/\\d{1,3})?\\b/]",
          message: "Raw Tailwind palette shade class is forbidden. Use semantic HSL design tokens.",
        },
        {
          selector:
            "Literal[value=/\\b(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|divide|placeholder:text)-(?:navy(?:-light|-dark)?|royal-blue|surface(?:-hover)?|appBg|appBorder|textPrimary|textSecondary|textMuted)(?:\\/\\d{1,3})?\\b/]",
          message: "Removed legacy color alias is forbidden. Use semantic HSL design tokens.",
        },
        {
          selector:
            "TemplateElement[value.raw=/\\b(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|divide|placeholder:text)-(?:navy(?:-light|-dark)?|royal-blue|surface(?:-hover)?|appBg|appBorder|textPrimary|textSecondary|textMuted)(?:\\/\\d{1,3})?\\b/]",
          message: "Removed legacy color alias is forbidden. Use semantic HSL design tokens.",
        },
        {
          selector:
            "Literal[value=/(?:^|\\s)(?!print:)(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|ring)-(?:white|black)(?:\\/\\d{1,3})?(?=$|\\s)/]",
          message:
            "Raw white/black color class outside print: is forbidden. Use semantic foreground/surface tokens (e.g. bg-card, text-primary-foreground).",
        },
        {
          selector:
            "TemplateElement[value.raw=/(?:^|\\s)(?!print:)(?:[a-z0-9-]+:)*!?(?:bg|text|border(?:-[trblxyse])?|ring)-(?:white|black)(?:\\/\\d{1,3})?(?=$|\\s)/]",
          message:
            "Raw white/black color class outside print: is forbidden. Use semantic foreground/surface tokens (e.g. bg-card, text-primary-foreground).",
        },
      ],
    },
  },
];

export default eslintConfig;

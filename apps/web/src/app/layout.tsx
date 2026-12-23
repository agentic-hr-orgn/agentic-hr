import type { Metadata } from "next";
import { cookies } from "next/headers";
import { ClerkProvider } from "@clerk/nextjs";
import { dark } from "@clerk/themes";
import { ThemeProvider } from "@/components/theme/theme-provider";
import { THEME_COOKIE_NAME, parseThemeCookie, resolveClerkPublishableKey } from "@/lib/theme";
import { CLERK_THEME_VARIABLES } from "@/lib/theme-constants";
import { QueryProvider } from "@/providers/query-provider";
import "./globals.css";

export const metadata: Metadata = {
  title: "Agentic HR Core — SME Workforce Platform",
  description:
    "Agentic AI Workforce for SMEs featuring DocuVerify, Screener, Code Tester, and Policy Brain.",
};

export default async function RootLayout({ children }: { children: React.ReactNode }) {
  const cookieStore = await cookies();
  const theme = parseThemeCookie(cookieStore.get(THEME_COOKIE_NAME)?.value);
  const clerkKey = resolveClerkPublishableKey(process.env);

  return (
    <ClerkProvider
      publishableKey={clerkKey}
      appearance={{
        baseTheme: theme === "dark" ? dark : undefined,
        variables: CLERK_THEME_VARIABLES[theme],
        elements: {
          card: "shadow-card border border-border rounded-medium bg-card text-card-foreground",
          formFieldInput:
            "border border-input bg-card text-foreground focus:border-primary focus:ring-1 focus:ring-ring",
          formButtonPrimary:
            "bg-primary hover:bg-primary-hover text-primary-foreground font-semibold transition-all shadow-button",
          organizationSwitcherTrigger:
            "border border-border rounded-medium px-3 py-1.5 hover:bg-accent text-foreground text-xs font-semibold shadow-sm",
        },
      }}
    >
      <html lang="en" data-theme={theme}>
        <body className="min-h-screen bg-background font-sans antialiased text-foreground">
          <ThemeProvider initialTheme={theme}>
            <QueryProvider>{children}</QueryProvider>
          </ThemeProvider>
        </body>
      </html>
    </ClerkProvider>
  );
}

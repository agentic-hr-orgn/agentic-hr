"use client";

import React, { createContext, useCallback, useContext, useMemo, useState } from "react";
import { useRouter } from "next/navigation";
import { DEFAULT_THEME, serializeThemeCookie, type Theme } from "@/lib/theme";

interface ThemeContextValue {
  theme: Theme;
  setTheme: (next: Theme) => void;
  toggleTheme: () => void;
}

const ThemeContext = createContext<ThemeContextValue | null>(null);

interface ThemeProviderProps {
  initialTheme: Theme;
  children: React.ReactNode;
}

export function ThemeProvider({ initialTheme, children }: ThemeProviderProps) {
  const router = useRouter();
  const [theme, setThemeState] = useState<Theme>(initialTheme);

  const setTheme = useCallback(
    (next: Theme) => {
      setThemeState(next);
      if (typeof document !== "undefined") {
        document.documentElement.dataset.theme = next;
        document.cookie = serializeThemeCookie(next);
      }
      router.refresh();
    },
    [router]
  );

  const toggleTheme = useCallback(() => {
    setTheme(theme === "dark" ? "light" : "dark");
  }, [setTheme, theme]);

  const value = useMemo<ThemeContextValue>(
    () => ({ theme, setTheme, toggleTheme }),
    [theme, setTheme, toggleTheme]
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

/**
 * Returns the active theme context.
 * Provides a safe standalone fallback when components such as `<Header />` are rendered
 * directly in isolated unit tests outside `<ThemeProvider>`.
 */
export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (ctx) {
    return ctx;
  }
  const applyStandaloneTheme = (next: Theme) => {
    if (typeof document !== "undefined") {
      document.documentElement.dataset.theme = next;
      document.cookie = serializeThemeCookie(next);
    }
  };
  return {
    theme: DEFAULT_THEME,
    setTheme: applyStandaloneTheme,
    toggleTheme: () => {
      const current =
        typeof document !== "undefined" && document.documentElement.dataset.theme === "dark"
          ? "dark"
          : "light";
      applyStandaloneTheme(current === "dark" ? "light" : "dark");
    },
  };
}

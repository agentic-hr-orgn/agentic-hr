import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Sidebar } from "@/components/layout/sidebar";
import { FEATURES } from "@/lib/features";

const notFoundMock = vi.fn(() => {
  throw new Error("NEXT_NOT_FOUND");
});

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
  notFound: () => notFoundMock(),
}));

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => ({
    isLoaded: true,
    isSignedIn: true,
    userId: "user-1",
    orgId: "org-1",
    getToken: vi.fn().mockResolvedValue("jwt"),
  }),
}));

vi.mock("@/hooks/use-backend-status", () => ({
  useBackendStatus: () => ({
    status: "offline",
    health: null,
    isLive: false,
    isOffline: true,
    isChecking: false,
    useFakeIntegrations: false,
    refetch: vi.fn(),
    isFetching: false,
  }),
}));

vi.mock("@/hooks/use-current-user", () => ({
  useCurrentUser: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
    error: null,
  }),
}));

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("P2-16: recruitment feature flag (NEXT_PUBLIC_FEATURE_RECRUITMENT)", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.clearAllMocks();
  });

  it("omits Candidates and Code Tester from Sidebar and calls notFound() on /candidates and /assessments when flag is off", async () => {
    vi.stubEnv("NEXT_PUBLIC_FEATURE_RECRUITMENT", "");
    expect(FEATURES.recruitment).toBe(false);

    renderWithQuery(<Sidebar />);
    expect(screen.queryByRole("link", { name: /Candidates/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Code Tester/i })).not.toBeInTheDocument();

    const { default: CandidatesPage } = await import("@/app/(dashboard)/candidates/page");
    const { default: AssessmentsPage } = await import("@/app/(dashboard)/assessments/page");
    expect(() => CandidatesPage()).toThrow("NEXT_NOT_FOUND");
    expect(() => AssessmentsPage()).toThrow("NEXT_NOT_FOUND");
    expect(notFoundMock).toHaveBeenCalledTimes(2);
  });

  it("exposes Candidates and Code Tester when NEXT_PUBLIC_FEATURE_RECRUITMENT=true", async () => {
    vi.stubEnv("NEXT_PUBLIC_FEATURE_RECRUITMENT", "true");
    expect(FEATURES.recruitment).toBe(true);

    renderWithQuery(<Sidebar />);
    expect(screen.getByRole("link", { name: /Candidates/i })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Code Tester/i })).toBeInTheDocument();

    const { default: CandidatesPage } = await import("@/app/(dashboard)/candidates/page");
    const { default: AssessmentsPage } = await import("@/app/(dashboard)/assessments/page");
    expect(() => CandidatesPage()).not.toThrow();
    expect(() => AssessmentsPage()).not.toThrow();
  });
});

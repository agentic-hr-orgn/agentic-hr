import fs from "node:fs";
import path from "node:path";
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, renderHook, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { queryKeys } from "@/lib/query-keys";
import { useQueryScope } from "@/hooks/use-query-scope";
import { AuthScopeBoundary } from "@/providers/auth-scope-boundary";
import { useConnectorStore } from "@/stores/connector-store";
import { useToastStore } from "@/stores/toast-store";
import { useUIStore } from "@/stores/ui-store";

interface MockAuthState {
  isLoaded: boolean;
  isSignedIn: boolean;
  userId: string | null;
  orgId: string | null;
  getToken: () => Promise<string | null>;
}

const mockAuthState: MockAuthState = {
  isLoaded: true,
  isSignedIn: true,
  userId: "user_a",
  orgId: "org_1",
  getToken: async () => "token-1",
};

const mockRouterRefresh = vi.fn();

vi.mock("@clerk/nextjs", () => ({
  useAuth: () => mockAuthState,
}));

vi.mock("next/navigation", () => ({
  useRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    refresh: mockRouterRefresh,
  }),
}));

describe("P2-24: user+org scoped query keys, AuthScopeBoundary & sign-out clearing", () => {
  const originalLocation = window.location;
  const assignSpy = vi.fn();

  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "false");
    mockAuthState.isLoaded = true;
    mockAuthState.isSignedIn = true;
    mockAuthState.userId = "user_a";
    mockAuthState.orgId = "org_1";
    useUIStore.getState().setSidebarOpen(false);
    useToastStore.getState().clearToasts();
    useConnectorStore.getState().reset();

    const loc = new URL("http://localhost:3000/");
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        href: loc.href,
        origin: loc.origin,
        pathname: loc.pathname,
        search: loc.search,
        hash: loc.hash,
        assign: assignSpy,
      },
    });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    Object.defineProperty(window, "location", {
      configurable: true,
      value: originalLocation,
    });
  });

  it("enforces domain-first scope-qualified keys and zero inline queryKey: [ outside query-keys.ts", () => {
    expect(queryKeys.tickets.me("user_a:org_1", "open")).toEqual([
      "tickets",
      "me",
      "user_a:org_1",
      "open",
    ]);
    expect(queryKeys.chat.messages("user_a:org_1", "sess-1")).toEqual([
      "chat",
      "messages",
      "user_a:org_1",
      "sess-1",
    ]);
    expect(queryKeys.employees.profile("user_a:org_1", "emp-1")).toEqual([
      "employees",
      "profile",
      "user_a:org_1",
      "emp-1",
    ]);

    const hooksDir = path.resolve(import.meta.dirname, "../hooks");
    const offenders: string[] = [];
    for (const name of fs.readdirSync(hooksDir)) {
      if (!name.endsWith(".ts")) continue;
      const content = fs.readFileSync(path.join(hooksDir, name), "utf8");
      if (/queryKey:\s*\[/.test(content)) {
        offenders.push(name);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("keeps cache on token refresh, clears cache & resets stores on user/org switch, and redirects on sign-out", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const cancelSpy = vi.spyOn(qc, "cancelQueries");

    qc.setQueryData(queryKeys.tickets.me("user_a:org_1"), [{ id: "t-secret-a" }]);
    qc.setQueryData(queryKeys.auth.me("user_a:org_1"), { email: "user-a@acme-tech.example" });
    useUIStore.getState().setSidebarOpen(true);
    useToastStore.getState().pushToast({ variant: "info", title: "Private toast" });
    useConnectorStore.getState().setBannerMessage("Connector banner");

    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <div>active-app</div>
        </AuthScopeBoundary>
      </QueryClientProvider>
    );

    // 1. Token refresh with same (userId, orgId) keeps cache intact
    mockAuthState.getToken = async () => "token-refreshed-2";
    rerender(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <div>active-app</div>
        </AuthScopeBoundary>
      </QueryClientProvider>
    );
    expect(qc.getQueryData(queryKeys.tickets.me("user_a:org_1"))).toEqual([{ id: "t-secret-a" }]);
    expect(assignSpy).not.toHaveBeenCalled();

    // 2. Switching userId in the same org clears cache & resets stores (User B never sees User A)
    act(() => {
      mockAuthState.userId = "user_b";
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <div>active-app</div>
        </AuthScopeBoundary>
      </QueryClientProvider>
    );
    expect(cancelSpy).toHaveBeenCalled();
    expect(qc.getQueryData(queryKeys.tickets.me("user_a:org_1"))).toBeUndefined();
    expect(qc.getQueryData(queryKeys.auth.me("user_b:org_1"))).toBeUndefined();
    expect(useUIStore.getState().isSidebarOpen).toBe(false);
    expect(useToastStore.getState().toasts).toEqual([]);
    expect(useConnectorStore.getState().bannerMessage).toBeNull();
    expect(assignSpy).not.toHaveBeenCalled();

    // 3. Switching orgId for same user clears cache & calls router.refresh()
    qc.setQueryData(queryKeys.tickets.me("user_b:org_1"), [{ id: "t-org-1" }]);
    act(() => {
      mockAuthState.orgId = "org_2";
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <div>active-app</div>
        </AuthScopeBoundary>
      </QueryClientProvider>
    );
    expect(qc.getQueryData(queryKeys.tickets.me("user_b:org_1"))).toBeUndefined();
    expect(mockRouterRefresh).toHaveBeenCalledTimes(1);

    // 4. Sign-out transition clears cache, resets stores, and hard-redirects to /sign-in
    qc.setQueryData(queryKeys.tickets.me("user_b:org_2"), [{ id: "t-org-2" }]);
    act(() => {
      mockAuthState.isSignedIn = false;
      mockAuthState.userId = null;
      mockAuthState.orgId = null;
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <div>active-app</div>
        </AuthScopeBoundary>
      </QueryClientProvider>
    );
    expect(qc.getQueryData(queryKeys.tickets.me("user_b:org_2"))).toBeUndefined();
    expect(assignSpy).toHaveBeenCalledWith(expect.stringMatching(/\/sign-in$/));
  });

  it("aborts in-flight queries when AuthScopeBoundary cancels on identity change", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let capturedSignal: AbortSignal | undefined;

    function SlowProbe() {
      useQuery({
        queryKey: queryKeys.tickets.me("user_a:org_1"),
        queryFn: async ({ signal }) => {
          capturedSignal = signal;
          await new Promise<void>(() => {});
          return [];
        },
      });
      return <span>probe</span>;
    }

    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <SlowProbe />
        </AuthScopeBoundary>
      </QueryClientProvider>
    );

    expect(screen.getByText("probe")).toBeInTheDocument();
    expect(capturedSignal?.aborted).toBe(false);

    act(() => {
      mockAuthState.userId = "user_b";
    });
    rerender(
      <QueryClientProvider client={qc}>
        <AuthScopeBoundary>
          <SlowProbe />
        </AuthScopeBoundary>
      </QueryClientProvider>
    );
    expect(capturedSignal?.aborted).toBe(true);
  });

  it("useQueryScope supports E2E fallback when NEXT_PUBLIC_E2E_MOCK_AUTH=true and fails closed otherwise", () => {
    mockAuthState.isLoaded = false;
    mockAuthState.isSignedIn = false;
    mockAuthState.userId = null;
    mockAuthState.orgId = null;

    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "false");
    const prodHook = renderHook(() => useQueryScope());
    expect(prodHook.result.current).toEqual({
      scope: "unauthenticated",
      userId: null,
      orgId: null,
      ready: false,
    });

    vi.stubEnv("NEXT_PUBLIC_E2E_MOCK_AUTH", "true");
    const e2eHook = renderHook(() => useQueryScope());
    expect(e2eHook.result.current).toEqual({
      scope: "e2e-user:e2e-org",
      userId: "e2e-user",
      orgId: "e2e-org",
      ready: true,
    });
  });
});

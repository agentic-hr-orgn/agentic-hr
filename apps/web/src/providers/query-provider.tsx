"use client";

import React, { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { USER_SCOPED_GC_TIME } from "@/lib/query-keys";
import { AuthScopeBoundary } from "@/providers/auth-scope-boundary";

export function QueryProvider({ children }: { children: React.ReactNode }) {
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            staleTime: 60 * 1000, // 1 minute
            gcTime: USER_SCOPED_GC_TIME, // 5 minutes
            refetchOnWindowFocus: false,
            retry: 1,
          },
        },
      })
  );

  return (
    <QueryClientProvider client={queryClient}>
      <AuthScopeBoundary>{children}</AuthScopeBoundary>
    </QueryClientProvider>
  );
}

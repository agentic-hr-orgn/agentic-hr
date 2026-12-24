"use client";

import React from "react";
import { Sidebar } from "./sidebar";
import { Header } from "./header";
import { ToastProvider } from "@/components/ui/toast-provider";

export function AppShell({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex min-h-screen bg-background text-foreground">
      {/* Static Desktop Sidebar + Mobile Radix Sheet */}
      <Sidebar />

      {/* Main Content Area (min-w-0 prevents horizontal overflow at 1280px) */}
      <div className="flex flex-1 flex-col min-h-screen min-w-0 md:ml-64">
        <Header />
        <main className="flex-1 p-4 md:p-8 max-w-7xl w-full mx-auto overflow-y-auto">
          {children}
        </main>
      </div>

      {/* Global Toast Stack */}
      <ToastProvider />
    </div>
  );
}

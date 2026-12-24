"use client";

import React from "react";
import Link from "next/link";
import { TerminalSquare, ShieldCheck, Cpu, Code2, ArrowLeft } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";

export function AssessmentsClient() {
  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-border pb-6">
        <div>
          <div className="flex items-center gap-2 mb-1">
            <Link
              href="/"
              className="text-xs text-muted-foreground hover:text-primary flex items-center gap-1 font-medium transition-colors"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              Dashboard
            </Link>
            <span className="text-muted-foreground text-xs">/</span>
            <span className="text-xs text-foreground font-semibold">Assessments</span>
          </div>
          <h1 className="text-2xl font-bold tracking-tight text-foreground">
            Code Tester &amp; Sandboxed Assessments
          </h1>
          <p className="text-xs md:text-sm text-muted-foreground">
            Isolated candidate technical assessment and test suite execution inside firewalled E2B
            cloud environments.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Badge variant="secondary">E2B Firewalled Sandbox</Badge>
          <Badge variant="warning">Feature Flagged</Badge>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
        <Card className="md:col-span-2">
          <CardHeader>
            <div className="flex items-center justify-between mb-2">
              <div className="h-9 w-9 rounded-medium bg-primary/10 flex items-center justify-center text-primary">
                <TerminalSquare className="h-5 w-5" aria-hidden="true" />
              </div>
              <Badge variant="primary">Agent 3: Code Tester</Badge>
            </div>
            <CardTitle className="text-base">Autonomous Technical Assessment</CardTitle>
            <CardDescription className="text-xs">
              Automated compilation, unit testing, and static evaluation in isolated environments.
            </CardDescription>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground space-y-4">
            <p>
              Candidates submit code solutions to real-world engineering challenges. The Code Tester
              agent provisions an ephemeral E2B sandbox, executes unit and integration tests,
              evaluates runtime performance, and scores code cleanliness.
            </p>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div className="p-3 bg-background rounded-small border border-border space-y-1">
                <span className="font-semibold text-foreground flex items-center gap-1.5">
                  <ShieldCheck className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                  Network Isolation
                </span>
                <span>
                  Sandboxes run with egress firewalls, preventing data exfiltration or external
                  network calls.
                </span>
              </div>
              <div className="p-3 bg-background rounded-small border border-border space-y-1">
                <span className="font-semibold text-foreground flex items-center gap-1.5">
                  <Cpu className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
                  Deterministic Grading
                </span>
                <span>
                  Grading is derived strictly from test suite results, not LLM speculation.
                </span>
              </div>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle className="text-sm font-bold text-foreground">
              Sandbox Specifications
            </CardTitle>
            <CardDescription className="text-xs">E2B Infrastructure Plan</CardDescription>
          </CardHeader>
          <CardContent className="text-xs text-muted-foreground space-y-3">
            <div className="border-b border-border pb-2">
              <span className="text-muted-foreground block">Execution Timeout</span>
              <span className="font-semibold text-foreground">60 seconds per test run</span>
            </div>
            <div className="border-b border-border pb-2">
              <span className="text-muted-foreground block">Supported Runtimes</span>
              <span className="font-semibold text-foreground">Python 3.13+, Node 24+, Go 1.22</span>
            </div>
            <div>
              <span className="text-muted-foreground block">Security Boundary</span>
              <span className="font-semibold text-foreground">
                Strict read-only filesystem mounts
              </span>
            </div>
          </CardContent>
        </Card>
      </div>

      <Card className="border-border bg-card">
        <CardHeader>
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Code2 className="h-4 w-4 text-primary" aria-hidden="true" />
              <CardTitle className="text-sm font-semibold text-foreground">
                Assessment Runner Unavailable
              </CardTitle>
            </div>
            <Badge variant="outline">Stage 8 Preview</Badge>
          </div>
          <CardDescription className="text-xs">
            Example candidate slot: candidate1@globex-corp.example
          </CardDescription>
        </CardHeader>
        <CardContent>
          <p className="text-xs text-muted-foreground">
            Live E2B sandbox execution and automated candidate scoring are not enabled yet. No
            sample test output is shown.
          </p>
        </CardContent>
      </Card>
    </div>
  );
}

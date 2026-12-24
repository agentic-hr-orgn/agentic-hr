export const USER_SCOPED_GC_TIME = 5 * 60 * 1000;

export interface EmployeeListKeyFilters {
  search?: string;
  departmentId?: string;
  status?: string;
  employmentType?: string;
  page?: number;
  pageSize?: number;
}

export interface NotificationListKeyFilters {
  unreadOnly: boolean;
  category: string;
  limit: number;
  offset: number;
}

export const queryKeys = {
  health: {
    status: () => ["health"] as const,
  },
  auth: {
    all: () => ["auth"] as const,
    me: (scope: string) => ["auth", "me", scope] as const,
  },
  connectors: {
    all: () => ["connectors"] as const,
    list: (scope: string) => ["connectors", "list", scope] as const,
    spreadsheetsAll: () => ["connectors", "spreadsheets"] as const,
    spreadsheets: (scope: string) => ["connectors", "spreadsheets", scope] as const,
  },
  settings: {
    all: () => ["settings"] as const,
    securityAll: () => ["settings", "security"] as const,
    security: (scope: string) => ["settings", "security", scope] as const,
  },
  approvals: {
    all: () => ["approvals"] as const,
    lists: () => ["approvals", "list"] as const,
    list: (scope: string, statusFilter?: string) =>
      ["approvals", "list", scope, statusFilter ?? null] as const,
    details: () => ["approvals", "detail"] as const,
    detail: (scope: string, id: string | null) => ["approvals", "detail", scope, id] as const,
    revisionsAll: () => ["approvals", "revisions"] as const,
    revisions: (scope: string, id: string | null) => ["approvals", "revisions", scope, id] as const,
  },
  attendance: {
    all: () => ["attendance"] as const,
    meTodayAll: () => ["attendance", "me-today"] as const,
    meToday: (scope: string) => ["attendance", "me-today", scope] as const,
    daily: (scope: string, targetDate: string, departmentId?: string) =>
      ["attendance", "daily", scope, targetDate, departmentId ?? "all"] as const,
    review: (scope: string, yearMonth: string) =>
      ["attendance", "review", scope, yearMonth] as const,
  },
  chat: {
    all: () => ["chat"] as const,
    sessionsAll: () => ["chat", "sessions"] as const,
    sessions: (scope: string) => ["chat", "sessions", scope] as const,
    messagesAll: () => ["chat", "messages"] as const,
    messages: (scope: string, sessionId: string | null | undefined) =>
      ["chat", "messages", scope, sessionId ?? null] as const,
    policyGapsAll: () => ["chat", "policy-gaps"] as const,
    policyGaps: (scope: string) => ["chat", "policy-gaps", scope] as const,
  },
  departments: {
    all: () => ["departments"] as const,
    list: (scope: string) => ["departments", "list", scope] as const,
  },
  employees: {
    all: () => ["employees"] as const,
    list: (scope: string, filters: EmployeeListKeyFilters) =>
      ["employees", "list", scope, filters] as const,
    profilesAll: () => ["employees", "profile"] as const,
    profile: (scope: string, employeeId: string | null) =>
      ["employees", "profile", scope, employeeId] as const,
    orgChartAll: () => ["employees", "org-chart"] as const,
    orgChart: (scope: string) => ["employees", "org-chart", scope] as const,
    documentsAll: () => ["employees", "documents"] as const,
    documents: (scope: string, employeeId: string | null) =>
      ["employees", "documents", scope, employeeId] as const,
  },
  leave: {
    all: () => ["leave"] as const,
    workWeekAll: () => ["leave", "work-week"] as const,
    workWeek: (scope: string) => ["leave", "work-week", scope] as const,
    typesAll: () => ["leave", "types"] as const,
    types: (scope: string, includeInactive: boolean) =>
      ["leave", "types", scope, includeInactive] as const,
    holidaysAll: () => ["leave", "holidays"] as const,
    holidays: (scope: string, year?: number) =>
      ["leave", "holidays", scope, year ?? "all"] as const,
    balancesAll: () => ["leave", "balances"] as const,
    myBalances: (scope: string, year?: number) =>
      ["leave", "balances", "me", scope, year ?? "current"] as const,
    allBalances: (scope: string, filters: { employeeId?: string; year?: number }) =>
      ["leave", "balances", "all", scope, filters] as const,
    myRequests: (scope: string) => ["leave", "requests", "me", scope] as const,
    inbox: (scope: string) => ["leave", "inbox", scope] as const,
    calendar: (
      scope: string,
      filters: { startDate?: string; endDate?: string; departmentId?: string }
    ) => ["leave", "calendar", scope, filters] as const,
    overview: (scope: string, statusFilter?: string) =>
      ["leave", "overview", scope, statusFilter || "all"] as const,
  },
  notifications: {
    all: () => ["notifications"] as const,
    list: (scope: string, filters: NotificationListKeyFilters) =>
      ["notifications", "list", scope, filters] as const,
  },
  onboarding: {
    all: () => ["onboarding"] as const,
    stateAll: () => ["onboarding", "state"] as const,
    state: (scope: string) => ["onboarding", "state", scope] as const,
    readinessAll: () => ["onboarding", "readiness"] as const,
    readiness: (scope: string) => ["onboarding", "readiness", scope] as const,
  },
  policies: {
    all: () => ["policies"] as const,
    list: (scope: string, filters?: object) => ["policies", "list", scope, filters ?? {}] as const,
    reviewQueueAll: () => ["policies", "review-queue"] as const,
    reviewQueue: (scope: string) => ["policies", "review-queue", scope] as const,
    previewAll: () => ["policies", "preview"] as const,
    preview: (scope: string, policyId: string | null | undefined) =>
      ["policies", "preview", scope, policyId ?? null] as const,
  },
  tickets: {
    all: () => ["tickets"] as const,
    me: (scope: string, status?: string) => ["tickets", "me", scope, status ?? null] as const,
    queue: (scope: string, filters?: object | null) =>
      ["tickets", "queue", scope, filters ?? null] as const,
    detail: (scope: string, ticketId: string | null | undefined) =>
      ["tickets", "detail", scope, ticketId ?? null] as const,
    rulesAll: () => ["tickets", "rules"] as const,
    rules: (scope: string) => ["tickets", "rules", scope] as const,
  },
} as const;

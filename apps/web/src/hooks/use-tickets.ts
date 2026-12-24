"use client";

import { useAuth } from "@clerk/nextjs";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  addTicketMessage,
  askHelpdesk,
  createTicket,
  getTicketDetail,
  listMyTickets,
  listStaffTicketQueue,
  listTicketRules,
  rateTicket,
  reopenTicket,
  updateTicket,
  updateTicketRule,
  type HelpdeskAskRequest,
  type HelpdeskAskResponse,
  type Stage7ApiResult,
  type Ticket,
  type TicketAssignmentRule,
  type TicketCategory,
  type TicketCreateRequest,
  type TicketDetail,
  type TicketMessage,
  type TicketMessageCreateRequest,
  type TicketPriority,
  type TicketRateRequest,
  type TicketReopenRequest,
  type TicketRuleUpdateRequest,
  type TicketStatus,
  type TicketUpdateRequest,
} from "@agentic-hr/contracts";
import { useHydrated } from "@/hooks/use-hydrated";
import { useQueryScope } from "@/hooks/use-query-scope";
import {
  ApiHttpError,
  ApiOfflineError,
  ApiTimeoutError,
  createTimedSignal,
  DEFAULT_API_TIMEOUT_MS,
  isAbortError,
} from "@/lib/api-request";
import { getAuthHeader } from "@/lib/auth-header";
import { API_BASE_URL } from "@/lib/platform";
import { queryKeys, USER_SCOPED_GC_TIME } from "@/lib/query-keys";

function unwrapStage7Result<T>(
  res: Stage7ApiResult<T>,
  offlineMessage = "OFFLINE: FastAPI backend is unreachable.",
  timedOut = false
): T {
  if (res.kind === "live") return res.data;
  if (res.kind === "http_error") {
    throw new ApiHttpError(res.status, res.code, res.message, res.body);
  }
  if (timedOut) {
    throw new ApiTimeoutError(DEFAULT_API_TIMEOUT_MS);
  }
  if (isAbortError(res.error) || res.error instanceof ApiOfflineError) {
    throw res.error;
  }
  throw new ApiOfflineError(offlineMessage);
}

async function runTimedStage7<T>(
  fn: (signal: AbortSignal) => Promise<Stage7ApiResult<T>>,
  offlineMessage: string
): Promise<T> {
  const timed = createTimedSignal(null, DEFAULT_API_TIMEOUT_MS);
  try {
    const res = await fn(timed.signal);
    return unwrapStage7Result(res, offlineMessage, timed.didTimeout());
  } finally {
    timed.cleanup();
  }
}

export function useMyTickets(filters?: { status?: TicketStatus }, options?: { enabled?: boolean }) {
  const hydrated = useHydrated();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();
  const enabled = options?.enabled ?? true;

  return useQuery<Ticket[], Error>({
    queryKey: queryKeys.tickets.me(scope, filters?.status),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const timed = createTimedSignal(signal, DEFAULT_API_TIMEOUT_MS);
      try {
        const res = await listMyTickets(filters, {
          baseUrl: API_BASE_URL,
          authHeader,
          signal: timed.signal,
        });
        return unwrapStage7Result(res, undefined, timed.didTimeout());
      } finally {
        timed.cleanup();
      }
    },
    enabled: hydrated && ready && enabled,
    staleTime: 1000 * 30,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

/**
 * Helpdesk staff queue hook (`GET /api/v1/tickets/queue`).
 * Defaults to `enabled: false` so plain Employees trigger zero background 403 requests.
 */
export function useStaffTicketQueue(
  filters?: {
    status?: TicketStatus;
    category?: TicketCategory;
    priority?: TicketPriority;
    assigned_to_user_id?: string;
  },
  options?: { enabled?: boolean }
) {
  const hydrated = useHydrated();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();
  const enabled = options?.enabled ?? false;

  return useQuery<Ticket[], Error>({
    queryKey: queryKeys.tickets.queue(scope, filters ?? null),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const timed = createTimedSignal(signal, DEFAULT_API_TIMEOUT_MS);
      try {
        const res = await listStaffTicketQueue(filters, {
          baseUrl: API_BASE_URL,
          authHeader,
          signal: timed.signal,
        });
        return unwrapStage7Result(res, undefined, timed.didTimeout());
      } finally {
        timed.cleanup();
      }
    },
    enabled: hydrated && ready && enabled,
    staleTime: 1000 * 30,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useTicketDetail(
  ticketId: string | null | undefined,
  options?: { enabled?: boolean }
) {
  const hydrated = useHydrated();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();
  const enabled = options?.enabled ?? true;

  return useQuery<TicketDetail, Error>({
    queryKey: queryKeys.tickets.detail(scope, ticketId),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const timed = createTimedSignal(signal, DEFAULT_API_TIMEOUT_MS);
      try {
        const res = await getTicketDetail(ticketId as string, {
          baseUrl: API_BASE_URL,
          authHeader,
          signal: timed.signal,
        });
        return unwrapStage7Result(res, undefined, timed.didTimeout());
      } finally {
        timed.cleanup();
      }
    },
    enabled: hydrated && ready && Boolean(ticketId) && enabled,
    staleTime: 1000 * 15,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useCreateTicket() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<Ticket, Error, TicketCreateRequest>({
    mutationFn: async (payload) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) => createTicket(payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; ticket could not be created."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets.all() });
    },
  });
}

export function useUpdateTicket() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<Ticket, Error, { ticketId: string; payload: TicketUpdateRequest }>({
    mutationFn: async ({ ticketId, payload }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) => updateTicket(ticketId, payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; ticket could not be updated."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets.all() });
    },
  });
}

export function useAddTicketMessage() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<
    TicketMessage,
    Error,
    { ticketId: string; payload: TicketMessageCreateRequest }
  >({
    mutationFn: async ({ ticketId, payload }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) =>
          addTicketMessage(ticketId, payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; reply could not be posted."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets.all() });
    },
  });
}

export function useRateTicket() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<Ticket, Error, { ticketId: string; payload: TicketRateRequest }>({
    mutationFn: async ({ ticketId, payload }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) => rateTicket(ticketId, payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; rating could not be submitted."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets.all() });
    },
  });
}

export function useReopenTicket() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<Ticket, Error, { ticketId: string; payload: TicketReopenRequest }>({
    mutationFn: async ({ ticketId, payload }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) => reopenTicket(ticketId, payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; ticket could not be reopened."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets.all() });
    },
  });
}

/**
 * Helpdesk assignment & SLA rules hook (`GET /api/v1/tickets/rules`).
 * Defaults to `enabled: false` so plain Employees/Managers without HR Head access trigger zero 403s.
 */
export function useTicketRules(options?: { enabled?: boolean }) {
  const hydrated = useHydrated();
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const { scope, ready } = useQueryScope();
  const enabled = options?.enabled ?? false;

  return useQuery<TicketAssignmentRule[], Error>({
    queryKey: queryKeys.tickets.rules(scope),
    queryFn: async ({ signal }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      const timed = createTimedSignal(signal, DEFAULT_API_TIMEOUT_MS);
      try {
        const res = await listTicketRules({
          baseUrl: API_BASE_URL,
          authHeader,
          signal: timed.signal,
        });
        return unwrapStage7Result(res, undefined, timed.didTimeout());
      } finally {
        timed.cleanup();
      }
    },
    enabled: hydrated && ready && enabled,
    staleTime: 1000 * 60,
    gcTime: USER_SCOPED_GC_TIME,
    retry: false,
  });
}

export function useUpdateTicketRule() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<
    TicketAssignmentRule,
    Error,
    { category: TicketCategory; payload: TicketRuleUpdateRequest }
  >({
    mutationFn: async ({ category, payload }) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) =>
          updateTicketRule(category, payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; routing rule could not be saved."
      );
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets.rulesAll() });
    },
  });
}

export function useAskHelpdesk() {
  const queryClient = useQueryClient();
  const { getToken, isLoaded, isSignedIn } = useAuth();

  return useMutation<HelpdeskAskResponse, Error, HelpdeskAskRequest>({
    mutationFn: async (payload) => {
      const authHeader = await getAuthHeader(getToken, isLoaded, isSignedIn);
      return runTimedStage7(
        (signal) => askHelpdesk(payload, { baseUrl: API_BASE_URL, authHeader, signal }),
        "OFFLINE: FastAPI backend is offline; Helpdesk assistant is unreachable."
      );
    },
    onSuccess: (data) => {
      if (data.ticket) {
        queryClient.invalidateQueries({ queryKey: queryKeys.tickets.all() });
      }
    },
  });
}

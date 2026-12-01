import {
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";

import { fetch as fetchWithAuth } from "@/core/api/fetcher";
import { getBackendBaseURL } from "@/core/config";
import { isStaticWebsiteOnly } from "@/core/static-mode";

import { PROJECTS_QUERY_KEY } from "./api";

class MemoryRequestError extends Error {
  constructor(readonly status: number) {
    super("Project memory request failed");
  }
}

export type ProjectRule = {
  id: string;
  state: "active" | "withdrawn" | "superseded";
  content: string | null;
  effective_on: string | null;
  retired_on: string | null;
  successor_fact_id: string | null;
};

export type PendingProjectRuleChange = {
  id: string;
  fact_id: string;
  old_content: string;
  source_quote: string;
  source_thread_id: string;
  source_message_seq: number;
  suggested_text: string | null;
  effective_on: string | null;
};

export type ProjectMemory = {
  enabled: boolean;
  max_facts: number;
  facts: {
    id: string;
    content: string;
    source_thread_id: string;
    created_at: string;
  }[];
  retained_rules?: ProjectRule[];
  next_rules_offset?: number | null;
  pending_rule_changes?: PendingProjectRuleChange[];
  can_manage_rules?: boolean;
};

function memoryFetch(projectId: string, suffix = "", init?: RequestInit) {
  return fetchWithAuth(
    `${getBackendBaseURL()}/api/projects/${encodeURIComponent(projectId)}/memory${suffix}`,
    init,
  );
}

async function memoryRequest<T>(
  projectId: string,
  suffix = "",
  init?: RequestInit,
): Promise<T> {
  const response = await memoryFetch(projectId, suffix, init);
  if (!response.ok) throw new MemoryRequestError(response.status);
  return (await response.json()) as T;
}

const memoryKey = (projectId: string) =>
  [...PROJECTS_QUERY_KEY, "memory", projectId] as const;

export function useProjectMemory(projectId: string) {
  const query = useInfiniteQuery({
    queryKey: memoryKey(projectId),
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) =>
      memoryRequest<ProjectMemory>(
        projectId,
        pageParam === 0 ? "" : `?rules_offset=${pageParam}`,
        { signal },
      ),
    getNextPageParam: (page) => page.next_rules_offset ?? undefined,
    enabled: !isStaticWebsiteOnly(),
    refetchInterval: 10_000,
    refetchIntervalInBackground: false,
  });
  const pages = query.data?.pages ?? [];
  const first = pages[0];
  const data = first
    ? {
        ...first,
        retained_rules: Array.from(
          new Map(
            pages
              .flatMap((page) => page.retained_rules ?? [])
              .map((rule) => [rule.id, rule]),
          ).values(),
        ),
      }
    : undefined;
  return { ...query, data };
}

type MemoryAction =
  | { kind: "toggle"; enabled: boolean }
  | { kind: "delete"; factId: string }
  | { kind: "promote"; factId: string; instructions: string }
  | { kind: "track"; factId: string }
  | {
      kind: "confirm";
      proposal: PendingProjectRuleChange;
      effectiveOn: string;
      successorText?: string;
    }
  | { kind: "ignore"; proposalId: string };

export function useProjectMemoryAction(projectId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationKey: [...PROJECTS_QUERY_KEY, "memory-action", projectId],
    mutationFn: async (action: MemoryAction) => {
      if (action.kind === "ignore") {
        const response = await memoryFetch(
          projectId,
          `/rule-proposals/${encodeURIComponent(action.proposalId)}`,
          { method: "DELETE" },
        );
        if (!response.ok) throw new MemoryRequestError(response.status);
        return {};
      }
      if (action.kind === "track" || action.kind === "confirm") {
        const factId =
          action.kind === "track" ? action.factId : action.proposal.fact_id;
        const memory = await memoryRequest<ProjectMemory>(
          projectId,
          `/${encodeURIComponent(factId)}/lifecycle`,
          {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(
              action.kind === "track"
                ? { operation: "track" }
                : {
                    operation: "retire",
                    proposal_id: action.proposal.id,
                    effective_on: action.effectiveOn,
                    source_thread_id: action.proposal.source_thread_id,
                    source_message_seq: action.proposal.source_message_seq,
                    source_quote: action.proposal.source_quote,
                    successor_text: action.successorText,
                  },
            ),
          },
        );
        return { memory };
      }
      if (action.kind === "promote") {
        return memoryRequest<{ memory: ProjectMemory; instructions: string }>(
          projectId,
          `/${encodeURIComponent(action.factId)}/promote`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              expected_instructions: action.instructions,
            }),
          },
        );
      }
      const memory = await memoryRequest<ProjectMemory>(
        projectId,
        action.kind === "delete" ? `/${encodeURIComponent(action.factId)}` : "",
        action.kind === "delete"
          ? { method: "DELETE" }
          : {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ enabled: action.enabled }),
            },
      );
      return { memory };
    },
    onSuccess: async (result) => {
      const queryKey = memoryKey(projectId);
      await client.cancelQueries({ queryKey, exact: true });
      if (result.memory) {
        const { enabled, facts, max_facts } = result.memory;
        client.setQueryData<{ pages: ProjectMemory[]; pageParams: number[] }>(
          queryKey,
          (data) =>
            data && {
              ...data,
              pages: data.pages.map((page, index) =>
                index === 0 ? { ...page, enabled, facts, max_facts } : page,
              ),
            },
        );
      }
      await Promise.all([
        client.invalidateQueries({ queryKey, exact: true }),
        client.invalidateQueries({
          queryKey: [...PROJECTS_QUERY_KEY, "detail", projectId],
        }),
      ]);
    },
    onError: (error) => {
      if (
        error instanceof MemoryRequestError &&
        [404, 409].includes(error.status)
      ) {
        void client.invalidateQueries({
          queryKey: memoryKey(projectId),
          exact: true,
        });
      }
    },
  });
}

export function useProjectMemoryMutationPending(projectId: string) {
  return (
    useIsMutating({
      mutationKey: [...PROJECTS_QUERY_KEY, "memory-action", projectId],
    }) > 0
  );
}

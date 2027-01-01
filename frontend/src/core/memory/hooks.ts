import {
  type QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { GatewayApiError } from "../api/errors";

import {
  clearMemory,
  confirmMemoryFact,
  createMemoryFact,
  deleteMemoryFact,
  importMemory,
  loadMemory,
  updateMemoryFact,
} from "./api";
import type {
  MemoryFactConfirmInput,
  MemoryFactInput,
  MemoryFactPatchInput,
  UserMemory,
} from "./types";

/**
 * Mutations can finish out of order: a delayed Confirm may arrive after a
 * Clear All. The document revision only grows, so an older response is ignored.
 */
async function storeMutationResult(
  queryClient: QueryClient,
  memory: UserMemory,
) {
  await queryClient.cancelQueries({ queryKey: ["memory"], exact: true });
  queryClient.setQueryData<UserMemory>(["memory"], (cached) =>
    cached?.revision != null &&
    memory.revision != null &&
    memory.revision < cached.revision
      ? cached
      : memory,
  );
}

export function useMemory() {
  const { data, isLoading, error } = useQuery({
    queryKey: ["memory"],
    queryFn: () => loadMemory(),
  });
  return { memory: data ?? null, isLoading, error };
}

export function useClearMemory() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () => clearMemory(),
    onSuccess: (memory) => storeMutationResult(queryClient, memory),
  });
}

export function useDeleteMemoryFact() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (factId: string) => deleteMemoryFact(factId),
    onSuccess: (memory) => storeMutationResult(queryClient, memory),
  });
}

export function useImportMemory() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (memory: UserMemory) => importMemory(memory),
    onSuccess: (memory) => storeMutationResult(queryClient, memory),
  });
}

export function useCreateMemoryFact() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (input: MemoryFactInput) => createMemoryFact(input),
    onSuccess: (memory) => storeMutationResult(queryClient, memory),
  });
}

export function useUpdateMemoryFact() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      factId,
      input,
    }: {
      factId: string;
      input: MemoryFactPatchInput;
    }) => updateMemoryFact(factId, input),
    onSuccess: (memory) => storeMutationResult(queryClient, memory),
  });
}

export function useConfirmMemoryFact() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({
      factId,
      ...input
    }: { factId: string } & MemoryFactConfirmInput) =>
      confirmMemoryFact(factId, input),
    retry: false,
    onSuccess: (memory) => storeMutationResult(queryClient, memory),
    onError: async (error) => {
      if (error instanceof GatewayApiError && error.status === 409) {
        await queryClient.invalidateQueries({
          queryKey: ["memory"],
          exact: true,
        });
      }
    },
  });
}

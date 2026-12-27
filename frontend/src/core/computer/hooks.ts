import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";

import {
  closeComputerSession,
  fetchComputerSession,
  INACTIVE_COMPUTER_SESSION,
} from "./api";

/** Poll interval while a session is active; an inactive session is not polled. */
export const COMPUTER_SESSION_POLL_MS = 5_000;

export const computerSessionQueryKey = (threadId: string) =>
  ["computer-session", threadId] as const;

/**
 * Status of the thread's desktop session.
 *
 * Polls only while a session is active. `activityKey` changes when the agent
 * starts, uses or closes a session, which refetches immediately; a thread
 * without Computer Use activity passes `enabled: false` and sends no request.
 */
export function useComputerSession(
  threadId: string,
  { enabled, activityKey }: { enabled: boolean; activityKey: number },
) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: computerSessionQueryKey(threadId),
    queryFn: ({ signal }) => fetchComputerSession(threadId, signal),
    enabled: enabled && Boolean(threadId),
    retry: false,
    refetchOnWindowFocus: true,
    refetchInterval: (current) =>
      current.state.data?.active ? COMPUTER_SESSION_POLL_MS : false,
    refetchIntervalInBackground: false,
  });

  const lastActivityKey = useRef(activityKey);
  useEffect(() => {
    if (lastActivityKey.current === activityKey) {
      return;
    }
    lastActivityKey.current = activityKey;
    if (enabled && threadId) {
      // Invalidation alone reuses an in-flight first read. Its stale inactive
      // result would leave the newly started session without a poll.
      const filters = {
        queryKey: computerSessionQueryKey(threadId),
        exact: true,
      };
      void queryClient
        .cancelQueries(filters)
        .then(() => queryClient.invalidateQueries(filters));
    }
  }, [activityKey, enabled, queryClient, threadId]);

  return query;
}

/** End the session; the cached status is replaced only after success. */
export function useCloseComputerSession(threadId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => closeComputerSession(threadId),
    onSuccess: async () => {
      const queryKey = computerSessionQueryKey(threadId);
      // Fence an in-flight poll so it cannot write the old session back.
      await queryClient.cancelQueries({ queryKey, exact: true });
      queryClient.setQueryData(queryKey, INACTIVE_COMPUTER_SESSION);
      await queryClient.invalidateQueries({ queryKey, exact: true });
    },
  });
}

/** Refetch the session now, for example after the stream reports a change. */
export function useRefreshComputerSession(threadId: string) {
  const queryClient = useQueryClient();
  return () =>
    queryClient.invalidateQueries({
      queryKey: computerSessionQueryKey(threadId),
      exact: true,
    });
}

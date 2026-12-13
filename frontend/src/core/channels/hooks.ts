import {
  type QueryClient,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import {
  configureChannelProvider,
  connectChannelProvider,
  disconnectChannelConnection,
  disconnectChannelProvider,
  listChannelConnections,
  listChannelProviders,
} from "./api";
import { connectExpiresAt, startConnectionPoll } from "./connect-poll";
import type { ChannelProviderId, ChannelRuntimeConfigValues } from "./types";

export const channelProviderQueryKey = ["channelProviders"] as const;
export const channelConnectionsQueryKey = ["channelConnections"] as const;

export function refreshChannelConnections(client: QueryClient) {
  void client.invalidateQueries({ queryKey: channelProviderQueryKey });
  void client.invalidateQueries({ queryKey: channelConnectionsQueryKey });
}

export function useChannelProviders() {
  const { data, isLoading, error } = useQuery({
    queryKey: channelProviderQueryKey,
    queryFn: () => listChannelProviders(),
  });
  return {
    enabled: data?.enabled ?? false,
    providers: data?.providers ?? [],
    isLoading,
    error,
  };
}

export function useChannelConnections() {
  const { data, isLoading, error } = useQuery({
    queryKey: channelConnectionsQueryKey,
    queryFn: () => listChannelConnections(),
  });
  return {
    connections: data ?? [],
    hasConnectionList: data !== undefined,
    isLoading,
    error,
  };
}

export function useConnectChannelProvider() {
  const queryClient = useQueryClient();
  const active = useRef<Map<ChannelProviderId, AbortController> | null>(null);
  const [pending, setPending] = useState<ChannelProviderId[]>([]);

  useEffect(() => {
    const attempts = new Map<ChannelProviderId, AbortController>();
    active.current = attempts;
    return () => {
      active.current = null;
      attempts.forEach((controller) => controller.abort());
    };
  }, []);

  // The one-time code and deep link go directly to the caller.
  async function connect(provider: ChannelProviderId) {
    const attempts = active.current;
    if (!attempts) throw new DOMException("Connection cancelled", "AbortError");
    attempts.get(provider)?.abort();
    const controller = new AbortController();
    attempts.set(provider, controller);
    setPending((current) =>
      current.includes(provider) ? current : [...current, provider],
    );
    try {
      const result = await connectChannelProvider(provider, {
        signal: controller.signal,
      });
      controller.signal.throwIfAborted();
      const refresh = () => refreshChannelConnections(queryClient);
      // A returning Telegram user can see actual accounts even if the
      // Gateway or the binding worker cannot confirm this individual receipt.
      window.addEventListener("focus", refresh);
      startConnectionPoll({
        provider,
        attemptId: result.attempt_id,
        expiresAt: connectExpiresAt(result.expires_in),
        signal: controller.signal,
        onFinish: () => {
          window.removeEventListener("focus", refresh);
          attempts.delete(provider);
          refresh();
        },
      });
      return result;
    } catch (error) {
      controller.signal.throwIfAborted();
      attempts.delete(provider);
      throw error;
    } finally {
      if (!controller.signal.aborted)
        setPending((current) => current.filter((id) => id !== provider));
    }
  }
  return {
    connect,
    isPending: (provider: ChannelProviderId) => pending.includes(provider),
  };
}

export function useConfigureChannelProvider() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      provider,
      values,
    }: {
      provider: ChannelProviderId;
      values: ChannelRuntimeConfigValues;
    }) => configureChannelProvider(provider, values),
    onSuccess: () => refreshChannelConnections(queryClient),
  });
}

export function useDisconnectChannelConnection() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (connectionId: string) =>
      disconnectChannelConnection(connectionId),
    onSuccess: () => refreshChannelConnections(queryClient),
  });
}

export function useDisconnectChannelProvider() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (provider: ChannelProviderId) =>
      disconnectChannelProvider(provider),
    onSuccess: () => refreshChannelConnections(queryClient),
  });
}

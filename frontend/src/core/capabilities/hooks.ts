import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { fetch } from "@/core/api/fetcher";
import { useAuth } from "@/core/auth/AuthProvider";
import { getBackendBaseURL } from "@/core/config";

import { CapabilityRequestError } from "./errors";
import type { InstallationList, PluginManifest } from "./types";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(
    `${getBackendBaseURL()}/api/capabilities/${path}`,
    init,
  );
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    const detail =
      body !== null &&
      typeof body === "object" &&
      "detail" in body &&
      typeof body.detail === "string"
        ? body.detail
        : null;
    throw new CapabilityRequestError(response.status, detail);
  }
  return response.json() as Promise<T>;
}
export function useCapabilityCatalog() {
  return useQuery({
    queryKey: ["capabilities", "catalog"],
    queryFn: () => request<PluginManifest[]>("catalog"),
    staleTime: 60_000,
  });
}
export function useCapabilityInstallations(adapter: string) {
  const { user } = useAuth();
  return useQuery(installationQuery(adapter, user?.id));
}
export function useInstallCapability() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      signal,
      ...body
    }: {
      plugin_id: string;
      name: string;
      configuration: Record<string, unknown>;
      /** Lets a closing dialog stop waiting; the Gateway may still finish the write. */
      signal?: AbortSignal;
    }) =>
      request<InstallationList>("installations", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, scope: "user" }),
        signal,
      }),
    onSuccess: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: ["capabilities"] }),
        client.invalidateQueries({ queryKey: ["mcpConfig"] }),
        client.invalidateQueries({ queryKey: ["skills"] }),
      ]);
    },
  });
}

export function installationQuery(adapter: string, userId?: string) {
  return {
    queryKey: ["capabilities", "installations", adapter, userId],
    queryFn: () =>
      request<InstallationList>(
        `installations/${encodeURIComponent(adapter)}?scope=all`,
      ),
  };
}

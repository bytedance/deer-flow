"use client";
import { useQuery } from "@tanstack/react-query";
import { toast } from "sonner";

import { useAuth } from "@/core/auth/AuthProvider";

import { fetchFrontendExtensions, frontendExtensionsQueryKey } from "./api";
import { parseRegistry } from "./catalog";
import { loadFrontendExtensions } from "./registry";
import { conversationText, latestVisibleAnswer } from "./services";

export function useExtensionCatalog() {
  return useQuery({
    queryKey: ["extension-registry"],
    queryFn: async ({ signal }) => {
      const response = await fetch(
        "https://deer-flow.github.io/deer-flow-registry/catalog.json",
        {
          credentials: "omit",
          referrerPolicy: "no-referrer",
          signal: AbortSignal.any([signal, AbortSignal.timeout(8000)]),
        },
      );
      if (!response.ok) throw new Error("Extension registry unavailable");
      return parseRegistry(await response.json());
    },
    staleTime: 15 * 60 * 1000,
    retry: false,
  });
}

export function useFrontendExtensions() {
  const { user } = useAuth();
  return useQuery({
    queryKey: [...frontendExtensionsQueryKey, user?.id],
    queryFn: async () =>
      loadFrontendExtensions(await fetchFrontendExtensions()),
    enabled: !!user,
    staleTime: Infinity,
    gcTime: Infinity,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: false,
  });
}
/** Eagerly capture the page's plugin set, even before its first chat is opened. */
export function ExtensionPageBootstrap() {
  useFrontendExtensions();
  return null;
}
export function useFrontendServices() {
  return {
    conversationText,
    latestVisibleAnswer,
    showMessage: (message: string) => toast.message(message),
  };
}

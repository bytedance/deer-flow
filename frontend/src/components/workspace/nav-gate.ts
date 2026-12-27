"use client";

import { useAgentsApiEnabled } from "@/core/agents";
import { useAuth } from "@/core/auth/AuthProvider";
import { useBotDeskUrl } from "@/core/bots/use-bot-desk-url";
import type { NavGateContext } from "@/core/settings/nav-layout";
import { isStaticWebsiteOnly } from "@/core/static-mode";

/**
 * Builds the availability context the sidebar and the customization dialog
 * pass to every registry entry.
 */
export function useNavGateContext(): NavGateContext {
  const { user } = useAuth();
  const { enabled: agentsEnabled } = useAgentsApiEnabled();
  const botsEnabled = useBotDeskUrl() !== null;
  return {
    user,
    staticMode: isStaticWebsiteOnly(),
    agentsEnabled,
    botsEnabled,
  };
}

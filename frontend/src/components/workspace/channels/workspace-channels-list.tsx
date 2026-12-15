"use client";

import { CheckIcon, LoaderCircleIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  SidebarGroup,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuItem,
} from "@/components/ui/sidebar";
import { Skeleton } from "@/components/ui/skeleton";
import { useAuth } from "@/core/auth/AuthProvider";
import { useChannelProviders } from "@/core/channels/hooks";
import {
  channelProviderName,
  channelProviderStatus,
  providerCanConnect,
  providerCanEditRuntimeConfig,
  providerNeedsRuntimeConfig,
  providerUnavailableReason,
} from "@/core/channels/provider-state";
import { useI18n } from "@/core/i18n/hooks";
import { cn } from "@/lib/utils";

import { openSettingsDialog } from "../settings/settings-dialog-store";
import { useWorkspaceSidebarExpanded } from "../workspace-sidebar-frame";

import { ChannelProviderIcon } from "./channel-provider-icon";
import { ChannelScheduledUpdates } from "./channel-scheduled-updates";
import { useChannelConnectFlow } from "./use-channel-connect-flow";

export function WorkspaceChannelsList() {
  const isSidebarOpen = useWorkspaceSidebarExpanded();
  const { t } = useI18n();
  const { user } = useAuth();
  const isAdmin = user?.system_role === "admin";
  const { enabled, providers, isLoading, error } = useChannelProviders();
  const flow = useChannelConnectFlow(isAdmin);
  const visibleProviders = providers.filter((provider) => provider.enabled);

  if (!isSidebarOpen) {
    return null;
  }

  if (isLoading) {
    return (
      <SidebarGroup className="pt-0">
        <SidebarGroupLabel>{t.sidebar.channels}</SidebarGroupLabel>
        <div className="space-y-2 px-2 py-1">
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-full" />
          <Skeleton className="h-8 w-full" />
        </div>
      </SidebarGroup>
    );
  }

  if (error || !enabled || visibleProviders.length === 0) {
    return null;
  }

  return (
    <SidebarGroup className="pt-0">
      <SidebarGroupLabel>{t.sidebar.channels}</SidebarGroupLabel>
      <SidebarMenu>
        {visibleProviders.map((provider) => {
          const needsSetup = providerNeedsRuntimeConfig(provider, isAdmin);
          const isConnected = channelProviderStatus(provider) === "connected";
          const isPending = flow.isPending(provider.provider);
          const canConnect = providerCanConnect(provider);
          const unavailableReason = providerUnavailableReason(
            provider,
            isAdmin,
            t,
          );

          return (
            <SidebarMenuItem key={provider.provider}>
              <div className="hover:bg-sidebar-accent flex flex-col rounded-md px-2 py-1 transition-colors">
                <div className="flex h-8 items-center gap-2">
                  <ChannelProviderIcon
                    provider={provider.provider}
                    className="size-5 shrink-0"
                  />
                  <span className="min-w-0 flex-1 truncate text-sm font-medium">
                    {channelProviderName(provider, t)}
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant={isConnected ? "outline" : "secondary"}
                    className={cn(
                      "h-8 w-24 px-2 text-xs",
                      isConnected && "gap-1",
                    )}
                    disabled={isPending}
                    title={unavailableReason}
                    onClick={() => {
                      if (
                        needsSetup ||
                        (isConnected &&
                          provider.personal_binding_enabled !== true &&
                          providerCanEditRuntimeConfig(provider, isAdmin))
                      ) {
                        flow.openRuntimeConfig(provider);
                      } else if (isConnected || !canConnect) {
                        openSettingsDialog("channels");
                      } else {
                        flow.startConnect(provider);
                      }
                    }}
                  >
                    {isPending ? (
                      <LoaderCircleIcon className="size-3.5 animate-spin" />
                    ) : isConnected ? (
                      <CheckIcon className="size-3.5" />
                    ) : null}
                    <span>
                      {isConnected
                        ? t.channels.connected
                        : needsSetup || canConnect
                          ? t.channels.connect
                          : t.channels.unavailableShort}
                    </span>
                  </Button>
                </div>
                {/* Only for a connected app, where the answer applies. Under the
                    name, full width: the row is too narrow beside the button. */}
                {isConnected ? (
                  <ChannelScheduledUpdates
                    provider={provider}
                    className="pb-0.5 pl-7 text-[11px] leading-snug [&_svg]:hidden"
                  />
                ) : null}
              </div>
            </SidebarMenuItem>
          );
        })}
      </SidebarMenu>
      {flow.dialogs}
    </SidebarGroup>
  );
}

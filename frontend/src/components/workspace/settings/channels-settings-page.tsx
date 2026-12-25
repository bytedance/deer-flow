"use client";

import {
  AlertCircleIcon,
  CheckCircle2Icon,
  LoaderCircleIcon,
  PlugIcon,
  UnplugIcon,
} from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Item,
  ItemActions,
  ItemContent,
  ItemDescription,
  ItemMedia,
  ItemTitle,
} from "@/components/ui/item";
import { useAuth } from "@/core/auth/AuthProvider";
import {
  useChannelConnections,
  useChannelProviders,
  useDisconnectChannelConnection,
  useDisconnectChannelProvider,
} from "@/core/channels/hooks";
import {
  channelConnectionLabel,
  type ChannelConnectionGroup,
  channelProviderName,
  channelProviderStatus,
  groupChannelConnections,
  needsDingTalkPrivateBinding,
  providerCanConnect,
  providerCanEditRuntimeConfig,
  providerNeedsRuntimeConfig,
  providerUnavailableReason,
} from "@/core/channels/provider-state";
import type { ChannelConnection, ChannelProvider } from "@/core/channels/types";
import { useI18n } from "@/core/i18n/hooks";
import { cn } from "@/lib/utils";

import { ChannelProviderIcon } from "../channels/channel-provider-icon";
import { ChannelScheduledUpdates } from "../channels/channel-scheduled-updates";
import { useChannelConnectFlow } from "../channels/use-channel-connect-flow";

import { SettingsSection } from "./settings-section";

function PersonalConnection({ connection }: { connection: ChannelConnection }) {
  const { t } = useI18n();
  const unlink = useDisconnectChannelConnection();
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 py-2">
      <span className="min-w-0 flex-1 text-sm break-words">
        {channelConnectionLabel(connection)}
      </span>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={unlink.isPending}
        onClick={() =>
          unlink.mutate(connection.id, {
            onSuccess: () => toast.success(t.channels.accountUnlinked),
            onError: (error) =>
              toast.error(error.message || t.channels.unavailable),
          })
        }
      >
        {unlink.isPending ? (
          <LoaderCircleIcon className="animate-spin" />
        ) : (
          <UnplugIcon />
        )}
        {t.channels.unlinkMyAccount}
      </Button>
    </li>
  );
}

function ChannelProviderItem({
  group: { id, provider, connections, bindingStatus },
  hasConnectionList,
  flow,
  isAdmin,
  onDisable,
}: {
  group: ChannelConnectionGroup;
  hasConnectionList: boolean;
  flow: ReturnType<typeof useChannelConnectFlow>;
  isAdmin: boolean;
  onDisable: (provider: ChannelProvider) => void;
}) {
  const { t } = useI18n();
  const name = channelProviderName(
    provider ?? { provider: id, display_name: id },
    t,
  );
  const hasConnection = connections.length > 0;
  const status = channelProviderStatus(
    provider,
    hasConnectionList ? hasConnection : undefined,
  );
  const isConnected = status === "connected";
  const reason = provider && providerUnavailableReason(provider, isAdmin, t);
  const description = [
    Object.hasOwn(t.channels.descriptions, id) && t.channels.descriptions[id],
    reason,
  ]
    .filter(Boolean)
    .join(" ");
  const canConnect = !!provider && providerCanConnect(provider, bindingStatus);
  const personalConnectLabel =
    isConnected && canConnect
      ? t.channels.addConnection
      : status === "revoked"
        ? t.channels.reconnect
        : t.channels.connect;
  const needsSetup =
    !!provider && providerNeedsRuntimeConfig(provider, isAdmin);
  const canDisable =
    provider?.enabled && isAdmin && (provider.configured || hasConnection);
  const pending = flow.isPending(id);

  return (
    <Item variant="outline" className="w-full items-start">
      <ItemMedia variant="icon" className="bg-background">
        <ChannelProviderIcon provider={id} className="size-5" />
      </ItemMedia>
      <ItemContent className="min-w-0">
        <ItemTitle className="w-full">
          <span className="truncate">{name}</span>
          <Badge
            variant={isConnected ? "default" : "outline"}
            className={cn(!isConnected && "text-muted-foreground")}
          >
            {isConnected ? <CheckCircle2Icon /> : <AlertCircleIcon />}
            {t.channels[status]}
          </Badge>
        </ItemTitle>
        {description && (
          <ItemDescription className="line-clamp-none">
            {description}
          </ItemDescription>
        )}
        {provider && (
          <ChannelScheduledUpdates
            provider={provider}
            connected={isConnected}
            className="mt-1"
          />
        )}
      </ItemContent>
      {provider && (canConnect || needsSetup) && (
        <ItemActions className="ml-auto">
          <Button
            type="button"
            size="sm"
            disabled={pending}
            onClick={() =>
              needsSetup
                ? flow.openRuntimeConfig(provider)
                : flow.startConnect(provider, bindingStatus)
            }
          >
            {pending ? (
              <LoaderCircleIcon className="animate-spin" />
            ) : (
              <PlugIcon />
            )}
            {canConnect && needsDingTalkPrivateBinding(provider)
              ? t.channels.linkPrivateChat
              : canConnect && provider.personal_binding_enabled === false
                ? t.channels.reconnectForNotifications
                : personalConnectLabel}
          </Button>
        </ItemActions>
      )}
      {hasConnection && (
        <ul className="w-full divide-y border-t">
          {connections.map((connection) => (
            <PersonalConnection key={connection.id} connection={connection} />
          ))}
        </ul>
      )}
      {provider && canDisable && (
        <div
          role="group"
          aria-label={t.channels.channelAdministration}
          className="flex w-full flex-wrap items-center justify-between gap-2 border-t pt-3"
        >
          <span className="text-muted-foreground text-sm">
            {t.channels.channelAdministration}
          </span>
          <ItemActions className="flex-wrap">
            {provider.configured &&
              providerCanEditRuntimeConfig(provider, isAdmin) && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={pending}
                  onClick={() => flow.openRuntimeConfig(provider)}
                >
                  {t.channels.modify}
                </Button>
              )}
            <Button
              type="button"
              variant="destructive"
              size="sm"
              disabled={pending}
              onClick={() => onDisable(provider)}
            >
              {t.channels.disableChannel}
            </Button>
          </ItemActions>
        </div>
      )}
    </Item>
  );
}

export function ChannelsSettingsPage() {
  const { t } = useI18n();
  const { user } = useAuth();
  const isAdmin = user?.system_role === "admin";
  const flow = useChannelConnectFlow(isAdmin);
  const {
    enabled,
    providers,
    isLoading: providersLoading,
    error: providersError,
  } = useChannelProviders();
  const {
    connections,
    hasConnectionList,
    isLoading: connectionsLoading,
    error: connectionsError,
  } = useChannelConnections();
  const groups = groupChannelConnections(providers, connections);
  const localOnly =
    providers.length > 0 &&
    providers.every((provider) => provider.personal_binding_enabled === false);
  const disabled = !enabled && !providersError;
  const isLoading =
    providersLoading || (!disabled && !localOnly && connectionsLoading);
  const loadError = providersError
    ? t.channels.providerListUnavailable
    : connectionsError && !localOnly
      ? t.channels.connectionListUnavailable
      : undefined;
  const [disableTarget, setDisableTarget] = useState<ChannelProvider | null>(
    null,
  );
  const disable = useDisconnectChannelProvider();

  return (
    <SettingsSection
      title={t.settings.channels.title}
      description={t.settings.channels.description}
    >
      {isLoading ? (
        <div className="text-muted-foreground text-sm">{t.common.loading}</div>
      ) : disabled ? (
        <div className="text-muted-foreground text-sm">
          {t.settings.channels.disabled}
        </div>
      ) : (
        <div className="flex w-full flex-col gap-4">
          {loadError && (
            <p role="alert" className="text-destructive text-sm">
              {loadError}
            </p>
          )}
          {groups.length === 0 && !loadError && (
            <p className="text-muted-foreground text-sm">
              {t.settings.channels.disabled}
            </p>
          )}
          {groups.map((group) => (
            <ChannelProviderItem
              key={group.id}
              group={group}
              hasConnectionList={hasConnectionList}
              flow={flow}
              isAdmin={isAdmin}
              onDisable={setDisableTarget}
            />
          ))}
        </div>
      )}
      {flow.dialogs}
      {isAdmin && disableTarget && (
        <Dialog
          open
          onOpenChange={(open) => {
            if (!open && !disable.isPending) setDisableTarget(null);
          }}
        >
          <DialogContent role="alertdialog" showCloseButton={false}>
            <DialogHeader>
              <DialogTitle>
                {t.channels.disableTitle(channelProviderName(disableTarget, t))}
              </DialogTitle>
              <DialogDescription>
                {t.channels.disableDescription(
                  channelProviderName(disableTarget, t),
                )}
              </DialogDescription>
            </DialogHeader>
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                disabled={disable.isPending}
                onClick={() => setDisableTarget(null)}
              >
                {t.common.cancel}
              </Button>
              <Button
                type="button"
                variant="destructive"
                disabled={disable.isPending}
                onClick={() =>
                  disable.mutate(disableTarget.provider, {
                    onSuccess: () => {
                      setDisableTarget(null);
                      toast.success(t.channels.disabled);
                    },
                    onError: (error) =>
                      toast.error(error.message || t.channels.unavailable),
                  })
                }
              >
                {disable.isPending && (
                  <LoaderCircleIcon className="animate-spin" />
                )}
                {t.channels.disableChannel}
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </SettingsSection>
  );
}

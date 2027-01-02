import type { Translations } from "@/core/i18n/locales/types";

import type { ChannelConnection, ChannelProvider } from "./types";

/**
 * The provider's name in the UI language ("企业微信", not the backend's
 * English "WeCom"), the same label the thread origin markers use. Providers
 * without a localized label keep the backend `display_name`.
 */
export function channelProviderName(
  provider: Pick<ChannelProvider, "provider" | "display_name">,
  t: Pick<Translations, "threads">,
): string {
  const localized: Record<string, string> = t.threads.origin.providers;
  return Object.hasOwn(localized, provider.provider)
    ? localized[provider.provider]!
    : provider.display_name;
}

/** WeChat owns the QR endpoints. Older Gateways omit setup metadata. */
export function providerUsesWechatQr(provider: ChannelProvider): boolean {
  return (
    provider.provider === "wechat" &&
    (provider.setup_mode === undefined || provider.setup_mode === "wechat_qr")
  );
}

export function channelConnectionLabel(connection: ChannelConnection): string {
  function identity(name?: string | null, id?: string | null) {
    if (!name) return id;
    return id && name !== id ? `${name} (${id})` : name;
  }
  const account = identity(
    connection.external_account_name,
    connection.external_account_id,
  );
  const workspace = identity(
    connection.workspace_name,
    connection.workspace_id,
  );
  const fallback =
    !connection.external_account_id && !connection.workspace_id
      ? connection.id
      : undefined;
  return [account, workspace, fallback].filter(Boolean).join(" · ");
}

export type ChannelBindingStatus = "connected" | "revoked";

export type ChannelConnectionGroup = {
  id: string;
  provider?: ChannelProvider;
  connections: ChannelConnection[];
  bindingStatus?: ChannelBindingStatus;
};

export function groupChannelConnections(
  providers: ChannelProvider[],
  connections: ChannelConnection[],
): ChannelConnectionGroup[] {
  const groups = new Map<string, ChannelConnectionGroup>();
  for (const provider of providers) {
    groups.set(provider.provider, {
      id: provider.provider,
      provider,
      connections: [],
    });
  }
  for (const connection of connections) {
    let group = groups.get(connection.provider);
    if (connection.status !== "connected") {
      if (group && connection.status === "revoked") {
        group.bindingStatus ??= "revoked";
      }
      continue;
    }
    // The provider catalog omits disabled channels. Their owner can still
    // unlink a saved account through the connection endpoint.
    if (!group) {
      group = { id: connection.provider, connections: [] };
      groups.set(group.id, group);
    }
    group.connections.push(connection);
    group.bindingStatus = "connected";
  }
  return [...groups.values()].filter(
    (group) => group.provider?.enabled === true || group.connections.length > 0,
  );
}

export function needsDingTalkPrivateBinding(
  provider: Pick<
    ChannelProvider,
    "provider" | "proactive_notifications" | "private_notification_ready"
  >,
): boolean {
  return (
    provider.provider === "dingtalk" &&
    provider.proactive_notifications === true &&
    provider.private_notification_ready !== true
  );
}

/** What the user must do before DingTalk notices can reach them, if anything. */
export function dingTalkPrivateChatHint(
  provider: Parameters<typeof needsDingTalkPrivateBinding>[0] &
    Pick<ChannelProvider, "private_notification_restricted">,
  t: Pick<Translations, "channels">,
): string | undefined {
  if (!needsDingTalkPrivateBinding(provider)) return;
  return provider.private_notification_restricted === true
    ? t.channels.scheduledUpdates.dingtalkRestricted
    : t.channels.scheduledUpdates.dingtalkPrivateBinding;
}

export function providerCanConnect(
  provider: ChannelProvider,
  bindingStatus?: ChannelBindingStatus,
): boolean {
  // Older Gateways also report a working loginless bot as "connected".
  const supportsBinding =
    provider.personal_binding_enabled ??
    (bindingStatus !== "connected" &&
      provider.connection_status !== "connected");
  const canRestoreNotifications =
    provider.personal_binding_enabled === false &&
    provider.proactive_notifications === true &&
    bindingStatus === "revoked";
  // Even a loginless bot needs a private /connect before it can send notices.
  const canBindPrivateChat =
    provider.auth_mode === "binding_code" &&
    needsDingTalkPrivateBinding(provider);
  return (
    (supportsBinding || canRestoreNotifications || canBindPrivateChat) &&
    provider.enabled &&
    provider.configured &&
    provider.connectable !== false &&
    !provider.unavailable_reason
  );
}

export function channelProviderStatus(
  provider: ChannelProvider | undefined,
  hasActiveConnection?: boolean,
) {
  if (!provider) return "unavailableShort";
  if (!provider.enabled) return "disabled";
  if (!provider.configured) return "unconfigured";
  if (provider.unavailable_reason || provider.connectable === false)
    return "unavailableShort";
  const summaryConnected = provider.connection_status === "connected";
  const connected =
    provider.personal_binding_enabled === true
      ? (hasActiveConnection ?? summaryConnected)
      : summaryConnected || hasActiveConnection;
  if (connected) return "connected";
  if (provider.connection_status === "pending") return "pending";
  if (provider.connection_status === "revoked") return "revoked";
  return "notConnected";
}

export function providerUnavailableReason(
  provider: ChannelProvider,
  isAdmin: boolean,
  t: Pick<Translations, "channels">,
): string | undefined {
  if (!provider.enabled) return t.channels.disabled;
  if (isAdmin && provider.unavailable_reason)
    return provider.unavailable_reason;
  if (!provider.configured)
    return isAdmin ? t.channels.unconfigured : t.channels.adminSetupRequired;
  if (provider.unavailable_reason || provider.connectable === false)
    return t.channels.unavailableShort;
}

export function providerNeedsRuntimeConfig(
  provider: ChannelProvider,
  isAdmin: boolean,
): boolean {
  return (
    !provider.configured && providerCanEditRuntimeConfig(provider, isAdmin)
  );
}

export function providerCanEditRuntimeConfig(
  provider: ChannelProvider,
  isAdmin: boolean,
): boolean {
  return (
    isAdmin && provider.enabled && (provider.credential_fields?.length ?? 0) > 0
  );
}

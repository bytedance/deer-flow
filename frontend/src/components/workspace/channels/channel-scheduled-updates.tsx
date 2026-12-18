"use client";

import { BellIcon, BellOffIcon } from "lucide-react";

import { needsDingTalkPrivateBinding } from "@/core/channels/provider-state";
import type { ChannelProvider } from "@/core/channels/types";
import { useI18n } from "@/core/i18n/hooks";
import { cn } from "@/lib/utils";

/**
 * Advertise proactive notification capability, not the user's delivery preference.
 * Preferences are managed once in Settings → Notifications. Older backends that
 * omit the capability render no claim about support.
 */
export function ChannelScheduledUpdates({
  provider,
  connected = true,
  className,
}: {
  provider: Pick<
    ChannelProvider,
    "provider" | "proactive_notifications" | "private_notification_ready"
  >;
  /** False for an app not connected yet: nothing is sent until it is. */
  connected?: boolean;
  className?: string;
}) {
  const { t } = useI18n();
  if (typeof provider.proactive_notifications !== "boolean") {
    return null;
  }
  const supported = provider.proactive_notifications;
  const Icon = supported ? BellIcon : BellOffIcon;
  return (
    <p
      data-testid="channel-scheduled-updates"
      data-supported={supported ? "true" : "false"}
      className={cn(
        "text-muted-foreground flex items-start gap-1.5 text-xs",
        className,
      )}
    >
      <Icon className="mt-px size-3.5 shrink-0" aria-hidden />
      <span>
        {!supported
          ? t.channels.scheduledUpdates.unsupported
          : needsDingTalkPrivateBinding(provider)
            ? t.channels.scheduledUpdates.dingtalkPrivateBinding
            : connected
              ? t.channels.scheduledUpdates.supported
              : t.channels.scheduledUpdates.supportedAfterConnect}
      </span>
    </p>
  );
}

"use client";

import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import {
  useConfigureChannelProvider,
  useConnectChannelProvider,
} from "@/core/channels/hooks";
import {
  closeConnectWindow,
  openConnectUrl,
  prepareConnectWindow,
} from "@/core/channels/open-connect-url";
import {
  type ChannelBindingStatus,
  providerCanConnect,
  providerUsesWechatQr,
  providerCanEditRuntimeConfig,
} from "@/core/channels/provider-state";
import type {
  ChannelProvider,
  ChannelRuntimeConfigValues,
} from "@/core/channels/types";
import { useI18n } from "@/core/i18n/hooks";

import { ChannelBindingCodeDialog } from "./channel-binding-code-dialog";
import { ChannelRuntimeConfigDialog } from "./channel-runtime-config-dialog";

type Setup = { provider: ChannelProvider; step: "setup" | "edit" | "binding" };

export function useChannelConnectFlow(isAdmin: boolean) {
  const { t } = useI18n();
  const { connect, isPending: isConnectPending } = useConnectChannelProvider();
  const configure = useConfigureChannelProvider();
  const [setup, setSetup] = useState<Setup | null>(null);
  const [binding, setBinding] = useState<ChannelProvider | null>(null);
  const setupGeneration = useRef(0);

  useEffect(
    () => () => {
      setupGeneration.current++;
    },
    [],
  );

  function changeSetup(next: Setup | null) {
    setupGeneration.current++;
    setSetup(next);
  }

  function openRuntimeConfig(provider: ChannelProvider) {
    if (providerCanEditRuntimeConfig(provider, isAdmin)) {
      changeSetup({ provider, step: provider.configured ? "edit" : "setup" });
    }
  }

  function startConnect(
    provider: ChannelProvider,
    bindingStatus?: ChannelBindingStatus,
    preparedWindow?: Window | null,
  ) {
    if (!providerCanConnect(provider, bindingStatus)) {
      closeConnectWindow(preparedWindow ?? null);
      return;
    }
    if (
      providerUsesWechatQr(provider) &&
      isAdmin &&
      bindingStatus !== "connected" &&
      provider.connection_status !== "connected"
    ) {
      // The first admin setup also offers QR recovery. Personal additions
      // use the same /connect command as other binding-code channels.
      closeConnectWindow(preparedWindow ?? null);
      changeSetup({ provider, step: "binding" });
      return;
    }
    if (provider.auth_mode === "binding_code") {
      closeConnectWindow(preparedWindow ?? null);
      setBinding(provider);
      return;
    }
    const connectWindow =
      preparedWindow !== undefined
        ? preparedWindow
        : provider.auth_mode === "deep_link"
          ? prepareConnectWindow()
          : null;
    void connect(provider.provider)
      .then((result) => {
        if (result.url) {
          openConnectUrl(result.url, connectWindow);
        } else {
          closeConnectWindow(connectWindow);
          toast.success(result.instruction);
        }
      })
      .catch((error: unknown) => {
        closeConnectWindow(connectWindow);
        if (error instanceof Error && error.name === "AbortError") return;
        toast.error(
          error instanceof Error ? error.message : t.channels.unavailable,
        );
      });
  }

  async function submitConfig(
    provider: ChannelProvider,
    values: ChannelRuntimeConfigValues,
  ) {
    if (!setup || !isAdmin) return;
    const generation = setupGeneration.current;
    const connectWindow =
      setup.step === "setup" && provider.auth_mode === "deep_link"
        ? prepareConnectWindow()
        : null;
    try {
      const updated = await configure.mutateAsync({
        provider: provider.provider,
        values,
      });
      if (generation !== setupGeneration.current) {
        closeConnectWindow(connectWindow);
        return;
      }
      if (providerUsesWechatQr(updated)) return updated;
      changeSetup(null);
      if (setup.step === "setup" && providerCanConnect(updated)) {
        startConnect(updated, undefined, connectWindow);
      } else {
        closeConnectWindow(connectWindow);
        toast.success(t.channels.runtimeSaved);
      }
    } catch (error) {
      closeConnectWindow(connectWindow);
      if (generation === setupGeneration.current)
        toast.error(
          error instanceof Error ? error.message : t.channels.unavailable,
        );
    }
  }

  return {
    startConnect,
    openRuntimeConfig,
    isPending: (provider: string) =>
      isConnectPending(provider) ||
      (configure.isPending && configure.variables?.provider === provider),
    dialogs: (
      <>
        {isAdmin && setup && (
          <ChannelRuntimeConfigDialog
            provider={setup.provider}
            initialStep={setup.step}
            open
            submitting={configure.isPending}
            onOpenChange={(open) => {
              if (!open) changeSetup(null);
            }}
            onConfigured={() => changeSetup(null)}
            onSubmit={submitConfig}
          />
        )}
        {binding && (
          <ChannelBindingCodeDialog
            provider={binding}
            open
            onOpenChange={(open) => {
              if (!open) setBinding(null);
            }}
          />
        )}
      </>
    ),
  };
}

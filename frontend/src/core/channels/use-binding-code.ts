import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { connectChannelProvider } from "./api";
import { connectExpiresAt, startConnectionPoll } from "./connect-poll";
import { refreshChannelConnections } from "./hooks";
import type { ChannelProviderId } from "./types";

/** Keep the receipt with the command across a WeChat rescan. */
export type PendingBindingCode = {
  code: string;
  attemptId?: string;
  expiresAt: number;
};

export type BindingCodeStage =
  | "loading"
  | "binding"
  | "connected"
  | "error"
  | "expired";

/** Issue or resume a command, and confirm only the attempt that issued it. */
export function useBindingCode({
  provider,
  bindingRequired = true,
  bindingToResume,
}: {
  provider: ChannelProviderId;
  bindingRequired?: boolean;
  bindingToResume?: PendingBindingCode | null;
}) {
  const queryClient = useQueryClient();
  const [stage, setStage] = useState<BindingCodeStage>(
    bindingRequired ? "loading" : "connected",
  );
  const [attempt, setAttempt] = useState(0);
  const [binding, setBinding] = useState<PendingBindingCode | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [copy, setCopy] = useState<"copied" | "failed" | null>(null);
  const activeBinding = useRef<PendingBindingCode | null>(null);

  useEffect(() => {
    setBinding(null);
    setCopy(null);
    setError(null);
    if (!bindingRequired) {
      setStage("connected");
      return;
    }

    const controller = new AbortController();
    const { signal } = controller;
    setStage("loading");
    // Strict Mode's setup/cleanup probe must not mint a second binding code.
    const start = setTimeout(() => {
      void (async () => {
        let nextBinding = bindingToResume;
        if (!nextBinding || nextBinding.expiresAt <= Date.now()) {
          const result = await connectChannelProvider(provider, { signal });
          if (signal.aborted) return;
          nextBinding = {
            code: result.code,
            attemptId: result.attempt_id,
            expiresAt: connectExpiresAt(result.expires_in),
          };
        }
        activeBinding.current = nextBinding;
        setBinding(nextBinding);
        setStage("binding");
        startConnectionPoll({
          provider,
          attemptId: nextBinding.attemptId,
          expiresAt: nextBinding.expiresAt,
          signal,
          onConnected: () => setStage("connected"),
          onExpired: () => setStage("expired"),
          // Older workers may bind the account without writing a receipt.
          onFinish: () => refreshChannelConnections(queryClient),
        });
      })().catch((reason: unknown) => {
        if (signal.aborted) return;
        setError(reason);
        setStage("error");
      });
    }, 0);
    return () => {
      controller.abort();
      clearTimeout(start);
      activeBinding.current = null;
    };
  }, [attempt, bindingRequired, bindingToResume, provider, queryClient]);

  return {
    stage,
    binding,
    command: binding ? `/connect ${binding.code}` : "",
    error,
    copied: copy === "copied",
    copyFailed: copy === "failed",
    reportCopy: (ok: boolean) => {
      if (binding && binding === activeBinding.current) {
        setCopy(ok ? "copied" : "failed");
      }
    },
    retry: () => setAttempt((value) => value + 1),
  };
}

"use client";

import { AlertCircleIcon, CheckCircle2Icon, Loader2Icon } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";

import { AuthShell } from "@/components/auth/auth-shell";
import { resolveAuthNextPath } from "@/core/auth/next-path";

export default function AuthCallbackPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const [status, setStatus] = useState<"loading" | "success" | "error">(
    "loading",
  );
  const calledRef = useRef(false);

  const doAuthCheck = useCallback(async () => {
    if (calledRef.current) return;
    calledRef.current = true;

    const next = resolveAuthNextPath(searchParams.get("next"));

    try {
      const res = await fetch("/api/v1/auth/me", { credentials: "include" });

      if (res.ok) {
        setStatus("success");
        // Small delay so the user sees the success message
        setTimeout(() => router.replace(next), 300);
      } else {
        setStatus("error");
        setTimeout(() => router.replace("/login?error=sso_failed"), 1500);
      }
    } catch {
      setStatus("error");
      setTimeout(() => router.replace("/login?error=sso_failed"), 1500);
    }
  }, [searchParams, router]);

  useEffect(() => {
    void doAuthCheck();
  }, [doAuthCheck]);

  return (
    <AuthShell contentClassName="text-center">
      {status === "loading" && (
        <div role="status" aria-live="polite">
          <Loader2Icon
            className="text-primary mx-auto mb-4 size-10 animate-spin"
            aria-hidden="true"
          />
          <p className="text-muted-foreground">Signing you in...</p>
        </div>
      )}
      {status === "success" && (
        <div role="status" aria-live="polite">
          <div className="bg-primary/10 text-primary mx-auto mb-4 flex size-12 items-center justify-center rounded-full">
            <CheckCircle2Icon className="size-7" aria-hidden="true" />
          </div>
          <p className="text-muted-foreground">Redirecting...</p>
        </div>
      )}
      {status === "error" && (
        <div role="alert">
          <div className="bg-destructive/10 text-destructive mx-auto mb-4 flex size-12 items-center justify-center rounded-full">
            <AlertCircleIcon className="size-7" aria-hidden="true" />
          </div>
          <p className="text-muted-foreground">
            Authentication failed. Redirecting to login...
          </p>
        </div>
      )}
    </AuthShell>
  );
}

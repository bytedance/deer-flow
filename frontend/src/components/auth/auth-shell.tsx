"use client";

import { AlertCircleIcon } from "lucide-react";
import { type ReactNode } from "react";

import { XiaoeMark } from "@/components/brand/xiaoe-mark";
import { useI18n } from "@/core/i18n/hooks";
import { DEFAULT_LOCALE } from "@/core/i18n/locale";
import { cn } from "@/lib/utils";

export type AuthShellProps = {
  children: ReactNode;
  className?: string;
  contentClassName?: string;
};

/**
 * Shared visual frame for auth screens: aurora wash, dot-matrix texture,
 * light beams, brand header, and a glass card with a glowing edge.
 */
export function AuthShell({
  children,
  className,
  contentClassName,
}: AuthShellProps) {
  const { t, locale } = useI18n();
  const activeLocale = locale ?? DEFAULT_LOCALE;
  const brandName = activeLocale === "zh-CN" ? "小易" : "XIAOE";

  return (
    <div
      data-testid="auth-shell"
      className="bg-background text-foreground relative flex min-h-screen items-center justify-center overflow-x-hidden overflow-y-auto px-4 py-10 sm:px-6"
    >
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 overflow-hidden"
      >
        <div className="bg-primary/12 absolute -top-48 left-1/2 h-[34rem] w-[34rem] -translate-x-1/2 rounded-full blur-3xl" />
        <div className="bg-chart-2/18 absolute top-1/4 -left-32 h-80 w-80 rounded-full blur-3xl" />
        <div className="bg-chart-4/16 absolute -right-32 bottom-0 h-96 w-96 rounded-full blur-3xl" />
        <div className="bg-chart-3/10 absolute top-1/2 left-1/3 h-72 w-72 rounded-full blur-3xl" />
        <div className="absolute inset-0 [background-image:radial-gradient(var(--border)_1px,transparent_1px)] [mask-image:radial-gradient(ellipse_at_center,black,transparent_78%)] [background-size:22px_22px] opacity-70" />
        <div className="from-primary/0 via-primary/10 to-primary/0 absolute -top-40 left-[14%] h-[150%] w-24 rotate-12 bg-gradient-to-b blur-2xl" />
        <div className="from-chart-2/0 via-chart-2/12 to-chart-2/0 absolute -top-40 right-[18%] h-[150%] w-16 -rotate-12 bg-gradient-to-b blur-2xl" />
        <div className="from-primary/0 via-primary/8 to-primary/0 absolute top-[-30%] left-[52%] h-[160%] w-10 rotate-6 bg-gradient-to-b blur-xl" />
      </div>

      <div className={cn("relative z-10 w-full max-w-md", className)}>
        <div className="mb-6 flex flex-col items-center text-center">
          <div className="border-border/60 bg-background/70 mb-4 inline-flex size-14 items-center justify-center rounded-2xl border shadow-sm backdrop-blur-xl">
            <XiaoeMark className="text-foreground size-8" />
          </div>
          <p className="text-foreground font-serif text-3xl tracking-[-0.02em]">
            {brandName}
          </p>
          <p className="text-muted-foreground mt-1.5 text-sm">
            {t.login.brandSubtitle}
          </p>
        </div>

        <div className="relative">
          <div
            aria-hidden="true"
            className="from-primary/45 via-chart-2/30 to-chart-4/35 absolute -inset-px rounded-3xl bg-gradient-to-br opacity-80 blur-[1px]"
          />
          <div
            className={cn(
              "border-border/60 bg-background/80 relative space-y-6 rounded-3xl border p-6 shadow-2xl backdrop-blur-xl sm:p-8",
              contentClassName,
            )}
          >
            {children}
          </div>
        </div>
      </div>
    </div>
  );
}

export function AuthErrorAlert({ children }: { children: ReactNode }) {
  return (
    <div
      role="alert"
      className="border-destructive/30 bg-destructive/8 text-destructive flex items-start gap-2.5 rounded-xl border px-3.5 py-2.5 text-sm leading-5"
    >
      <AlertCircleIcon className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span className="min-w-0 break-words">{children}</span>
    </div>
  );
}

"use client";

import { CalendarIcon, RocketIcon } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { useMemo } from "react";

import { useI18n } from "@/core/i18n/hooks";
import { DEFAULT_LOCALE } from "@/core/i18n/locale";
import { cn } from "@/lib/utils";

import { AuroraText } from "../ui/aurora-text";

import { formatWelcomeDate } from "./welcome-date";

function WelcomeDescription({ children }: { children: string }) {
  return (
    <p className="max-w-full text-wrap break-words whitespace-pre-line">
      {children}
    </p>
  );
}

export function Welcome({
  className,
  mode,
}: {
  className?: string;
  mode?: "ultra" | "pro" | "thinking" | "flash";
}) {
  const { t, locale } = useI18n();
  const activeLocale = locale ?? DEFAULT_LOCALE;
  const searchParams = useSearchParams();
  const isUltra = useMemo(() => mode === "ultra", [mode]);
  const colors = useMemo(() => {
    if (isUltra) {
      return ["#efefbb", "#e9c665", "#e3a812"];
    }
    return ["var(--color-foreground)"];
  }, [isUltra]);
  const DateIcon = isUltra ? RocketIcon : CalendarIcon;
  const dateLabel = formatWelcomeDate(new Date(), activeLocale);

  return (
    <div
      className={cn(
        "mx-auto flex w-full max-w-full flex-col items-center justify-center gap-2 px-4 py-4 text-center sm:px-8",
        className,
      )}
    >
      <div className="max-w-full text-2xl font-bold">
        {searchParams.get("mode") === "skill" ? (
          `✨ ${t.welcome.createYourOwnSkill} ✨`
        ) : (
          <div className="flex max-w-full flex-wrap items-center justify-center gap-2">
            <span
              data-testid="welcome-date-icon"
              aria-hidden="true"
              className={cn(
                "inline-flex shrink-0 items-center",
                isUltra ? "text-[#e9c665]" : "text-foreground",
              )}
            >
              <DateIcon className="size-6" />
            </span>
            <AuroraText colors={colors}>{dateLabel}</AuroraText>
          </div>
        )}
      </div>
      {searchParams.get("mode") === "skill" ? (
        <div className="text-muted-foreground max-w-full text-sm">
          <WelcomeDescription>
            {t.welcome.createYourOwnSkillDescription}
          </WelcomeDescription>
        </div>
      ) : (
        <div className="text-muted-foreground max-w-full text-sm">
          <WelcomeDescription>{t.welcome.description}</WelcomeDescription>
        </div>
      )}
    </div>
  );
}

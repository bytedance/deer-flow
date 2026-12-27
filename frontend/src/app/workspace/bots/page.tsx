"use client";

import { Suspense } from "react";

import { BotWorkspace } from "@/components/workspace/bots/bot-workspace";
import {
  WorkspaceContainer,
  WorkspaceHeader,
} from "@/components/workspace/workspace-container";
import { useBotDeskUrl } from "@/core/bots/use-bot-desk-url";
import { useI18n } from "@/core/i18n/hooks";

export default function BotsPage() {
  const { t } = useI18n();
  const url = useBotDeskUrl();
  return (
    <WorkspaceContainer>
      <title>{t.bots.title + " - " + t.pages.appName}</title>
      <WorkspaceHeader />
      <main className="min-h-0 flex-1 overflow-y-auto px-4">
        <Suspense>
          {url ? (
            <BotWorkspace key={url} url={url} />
          ) : (
            <p className="mx-auto max-w-xl py-16 text-sm">{t.bots.disabled}</p>
          )}
        </Suspense>
      </main>
    </WorkspaceContainer>
  );
}

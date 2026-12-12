"use client";

import { Button } from "@/components/ui/button";
import { useI18n } from "@/core/i18n/hooks";

export function WorkerAuthorizationAlert({
  canRenew,
  busy,
  onRenew,
}: {
  canRenew: boolean;
  busy: boolean;
  onRenew: () => void;
}) {
  const { t } = useI18n();
  return (
    <div
      role="alert"
      className="bg-muted flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-sm"
    >
      <p>{t.coordinationTasks.authorizationExpired}</p>
      {canRenew && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={onRenew}
        >
          {t.coordinationTasks.renewAuthorization}
        </Button>
      )}
    </div>
  );
}

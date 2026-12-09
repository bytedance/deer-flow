"use client";

import {
  CheckCircle2Icon,
  CircleAlertIcon,
  DownloadIcon,
  Loader2Icon,
  RefreshCwIcon,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  blockerText,
  classifyInstallFailure,
  computerUseState,
  fillVersion,
  findComputerUseInstallation,
  permissionLabel,
  permissionState,
  refusalText,
  COMPUTER_USE_ADAPTER,
  type InstallFailure,
} from "@/core/capabilities/computer-use";
import {
  computerUseCopy,
  type ComputerUseCopy,
} from "@/core/capabilities/copy";
import {
  useCapabilityInstallations,
  useInstallCapability,
} from "@/core/capabilities/hooks";
import type {
  CapabilityInstallation,
  ComputerUseInstallationStatus,
} from "@/core/capabilities/types";
import { useI18n } from "@/core/i18n/hooks";

import type { PluginSettingsProps } from "./plugin-adapters";
import { catalogText } from "./plugin-catalog";

function StatusRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-4 py-1.5">
      <dt className="text-muted-foreground text-sm">{label}</dt>
      <dd className="text-right text-sm font-medium">{value}</dd>
    </div>
  );
}

function StatusSummary({
  item,
  status,
  copy,
}: {
  item: CapabilityInstallation;
  status: ComputerUseInstallationStatus | null;
  copy: ComputerUseCopy;
}) {
  const enabled = item.enabled === true;
  const backend = status?.backend ?? null;
  const ready = computerUseState(item) === "ready";
  return (
    <dl className="divide-y rounded-lg border px-3">
      <StatusRow label={copy.enabled} value={enabled ? copy.yes : copy.no} />
      {enabled && backend === "remote_cua" && (
        <>
          <StatusRow label={copy.runtime} value={copy.remoteRuntime} />
          <StatusRow
            label={copy.endpoint}
            value={
              item.installed ? copy.endpointConfigured : copy.endpointMissing
            }
          />
        </>
      )}
      {enabled && backend === "local_cua_driver" && (
        <>
          <StatusRow label={copy.runtime} value={copy.localDriver} />
          <StatusRow
            label={copy.driver}
            value={
              item.installed
                ? fillVersion(copy.driverInstalled, item.version)
                : fillVersion(
                    copy.driverMissing,
                    status?.pinned_driver_version ?? null,
                  )
            }
          />
        </>
      )}
      {enabled && (
        <StatusRow
          label={copy.readiness}
          value={ready ? copy.ready : copy.notReady}
        />
      )}
    </dl>
  );
}

function Blockers({
  status,
  item,
  copy,
}: {
  status: ComputerUseInstallationStatus | null;
  item: CapabilityInstallation;
  copy: ComputerUseCopy;
}) {
  // Registration and local-driver readiness can both report MULTI_PROCESS, so
  // each code is listed once.
  const blockers = status
    ? [
        ...new Map(
          status.blockers.map((blocker) => [
            blocker.code,
            { key: blocker.code, text: blockerText(blocker, copy) },
          ]),
        ).values(),
      ]
    : item.description
      ? [{ key: "description", text: item.description }]
      : [];
  if (blockers.length === 0) return null;
  return (
    <section aria-labelledby="computer-use-blockers" className="space-y-2">
      <h3 id="computer-use-blockers" className="text-sm font-medium">
        {copy.blockersHeading}
      </h3>
      <ul className="space-y-1.5">
        {blockers.map((blocker) => (
          <li key={blocker.key} className="flex gap-2 text-sm leading-6">
            <CircleAlertIcon
              aria-hidden
              className="text-muted-foreground mt-1 size-4 shrink-0"
            />
            <span>{blocker.text}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}

function Permissions({
  status,
  copy,
}: {
  status: ComputerUseInstallationStatus;
  copy: ComputerUseCopy;
}) {
  const entries = Object.entries(status.permissions);
  if (entries.length === 0) return null;
  return (
    <section aria-labelledby="computer-use-permissions" className="space-y-2">
      <h3 id="computer-use-permissions" className="text-sm font-medium">
        {copy.permissionsHeading}
      </h3>
      <dl className="divide-y rounded-lg border px-3">
        {entries.map(([key, value]) => (
          <StatusRow
            key={key}
            label={permissionLabel(key, copy)}
            value={copy[permissionState(value)]}
          />
        ))}
      </dl>
      {entries.some(([, value]) => value !== true) && (
        <p className="text-muted-foreground text-xs leading-5">
          {copy.permissionsHint}
        </p>
      )}
    </section>
  );
}

function InstallSection({
  item,
  status,
  canManage,
  pending,
  onInstall,
  copy,
}: {
  item: CapabilityInstallation;
  status: ComputerUseInstallationStatus;
  canManage: boolean;
  pending: boolean;
  onInstall: () => void;
  copy: ComputerUseCopy;
}) {
  // A disabled deployment has nothing to install yet; its DISABLED blocker
  // already says why. A remote runtime still states that nothing is installed
  // on the Gateway host, because no blocker reports that.
  if (item.enabled !== true) return null;
  const local = status.backend === "local_cua_driver";
  let body: React.ReactNode;
  if (local && item.installed) {
    body = (
      <p className="flex gap-2 text-sm leading-6">
        <CheckCircle2Icon aria-hidden className="mt-1 size-4 shrink-0" />
        <span>{copy.installDone}</span>
      </p>
    );
  } else if (local && status.host_install_available) {
    body = (
      <>
        <p className="text-muted-foreground text-sm leading-6">
          {fillVersion(copy.installDescription, status.pinned_driver_version)}
        </p>
        {canManage ? (
          <Button type="button" disabled={pending} onClick={onInstall}>
            {pending ? (
              <Loader2Icon aria-hidden className="size-4 animate-spin" />
            ) : (
              <DownloadIcon aria-hidden className="size-4" />
            )}
            {copy.installButton}
          </Button>
        ) : (
          <p className="text-muted-foreground text-sm">
            {copy.installAdminOnly}
          </p>
        )}
      </>
    );
  } else {
    body = (
      <p className="text-sm leading-6">
        <span className="font-medium">{copy.installUnavailable}: </span>
        {refusalText(status.host_install_refusal, copy)}
      </p>
    );
  }
  return (
    <section aria-labelledby="computer-use-install" className="space-y-2">
      <h3 id="computer-use-install" className="text-sm font-medium">
        {copy.installHeading}
      </h3>
      {body}
    </section>
  );
}

/**
 * Reports Computer Use readiness from the Gateway's adapter projection and
 * offers the pinned driver install only where the Gateway would accept it.
 */
export function ComputerUsePluginSettings({
  plugin,
  canManage,
}: PluginSettingsProps) {
  const { locale } = useI18n();
  const copy = computerUseCopy(locale);
  const installations = useCapabilityInstallations(COMPUTER_USE_ADAPTER);
  const install = useInstallCapability();
  const [failure, setFailure] = useState<InstallFailure | null>(null);
  const [pending, setPending] = useState(false);
  const controllerRef = useRef<AbortController | null>(null);
  // Closing the dialog stops waiting for the install; its result reaches the
  // gallery through the capabilities refetch, never through this unmounted view.
  useEffect(() => () => controllerRef.current?.abort(), []);

  const item = findComputerUseInstallation(
    installations.data?.items,
    plugin.id,
  );
  const status = item?.computer_use ?? null;
  const mayInstall = canManage && installations.data?.can_manage === true;

  async function runInstall() {
    if (controllerRef.current) return;
    const controller = new AbortController();
    controllerRef.current = controller;
    setFailure(null);
    setPending(true);
    try {
      await install.mutateAsync({
        plugin_id: plugin.id,
        name: plugin.id,
        configuration: {},
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      toast.success(copy.installSucceeded);
    } catch (error) {
      if (controller.signal.aborted) return;
      setFailure(classifyInstallFailure(error));
      // Re-read the status so a refusal shows the current reason. The write
      // itself is never retried automatically.
      void installations.refetch();
    } finally {
      if (controllerRef.current === controller) {
        controllerRef.current = null;
        setPending(false);
      }
    }
  }

  return (
    <div className="space-y-5">
      <p className="text-muted-foreground text-sm leading-6">
        {catalogText(plugin.setup, locale)}
      </p>
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-medium">{copy.statusHeading}</h3>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          disabled={installations.isFetching || pending}
          onClick={() => void installations.refetch()}
        >
          <RefreshCwIcon
            aria-hidden
            className={
              installations.isFetching ? "size-4 animate-spin" : "size-4"
            }
          />
          {copy.refresh}
        </Button>
      </div>
      {installations.isPending && (
        <p role="status" className="text-muted-foreground text-sm">
          {copy.statusLoading}
        </p>
      )}
      {installations.isError && !item && (
        <p role="alert" className="text-destructive text-sm">
          {copy.statusUnavailable}
        </p>
      )}
      {installations.isSuccess && !item && (
        <p className="text-muted-foreground text-sm">{copy.statusMissing}</p>
      )}
      {item && (
        <>
          <StatusSummary item={item} status={status} copy={copy} />
          <Blockers item={item} status={status} copy={copy} />
          {status?.backend === "local_cua_driver" &&
            item.enabled === true &&
            item.installed && <Permissions status={status} copy={copy} />}
          {status && (
            <InstallSection
              item={item}
              status={status}
              canManage={mayInstall}
              pending={pending}
              onInstall={() => void runInstall()}
              copy={copy}
            />
          )}
        </>
      )}
      {/* Outside the install section: a refusal can refresh the status into a
          state that no longer renders that section. */}
      {pending && (
        <p role="status" className="text-muted-foreground text-sm">
          {copy.installing}
        </p>
      )}
      {failure && (
        <p role="alert" className="text-destructive text-sm">
          {copy.errors[failure]}
        </p>
      )}
    </div>
  );
}

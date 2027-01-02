import { cookies } from "next/headers";
import { Toaster } from "sonner";

import { QueryClientProvider } from "@/components/query-client-provider";
import { SidebarInset, SidebarProvider } from "@/components/ui/sidebar";
import { CommandPalette } from "@/components/workspace/command-palette";
import { GatewayOfflineBanner } from "@/components/workspace/gateway-offline-banner";
import { ModelLoadErrorBanner } from "@/components/workspace/model-load-error-banner";
import { SettingsDialogHost } from "@/components/workspace/settings";
import { WorkspaceSidebarScheduleProvider } from "@/components/workspace/sidebar-schedule-status";
import { WorkspaceSettingsDeepLink } from "@/components/workspace/workspace-settings-deep-link";
import { WorkspaceSidebar } from "@/components/workspace/workspace-sidebar";
import { ExtensionPageBootstrap } from "@/core/extensions/hooks";
import {
  NAV_LAYOUT_COOKIE,
  parseNavLayoutCookie,
} from "@/core/settings/nav-layout";
import { UserPreferencesBoundary } from "@/core/settings/user-preferences-boundary";

function parseSidebarOpenCookie(
  value: string | undefined,
): boolean | undefined {
  if (value === "true") return true;
  if (value === "false") return false;
  return undefined;
}

export async function WorkspaceContent({
  children,
  gatewayUnavailable = false,
}: Readonly<{
  children: React.ReactNode;
  gatewayUnavailable?: boolean;
}>) {
  const cookieStore = await cookies();
  const initialSidebarOpen = parseSidebarOpenCookie(
    cookieStore.get("sidebar_state")?.value,
  );
  // The nav order is a client preference, but the cookie mirror lets the
  // first paint use it instead of the shipped order.
  const initialNavLayout = parseNavLayoutCookie(
    cookieStore.get(NAV_LAYOUT_COOKIE)?.value,
  );

  return (
    // The preferences boundary sits above the query client: the query client
    // returns null for a confirmed logout, and unmounting the boundary there
    // would skip resetting the account layout cookie.
    <UserPreferencesBoundary initialNavLayout={initialNavLayout}>
      <QueryClientProvider>
        <ExtensionPageBootstrap />
        <SidebarProvider className="h-screen" defaultOpen={initialSidebarOpen}>
          <WorkspaceSidebarScheduleProvider>
            <WorkspaceSidebar initialNavLayout={initialNavLayout} />
            <SidebarInset className="min-w-0">
              <GatewayOfflineBanner gatewayUnavailable={gatewayUnavailable} />
              <ModelLoadErrorBanner gatewayUnavailable={gatewayUnavailable} />
              {children}
            </SidebarInset>
          </WorkspaceSidebarScheduleProvider>
        </SidebarProvider>
        <CommandPalette />
        <SettingsDialogHost />
        <WorkspaceSettingsDeepLink />
        <Toaster position="top-center" />
      </QueryClientProvider>
    </UserPreferencesBoundary>
  );
}

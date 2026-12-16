"use client";

import { SettingsIcon } from "lucide-react";

import {
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar";
import { useI18n } from "@/core/i18n/hooks";

import { useSettingsDialog } from "./settings";
import { useWorkspaceSidebarExpanded } from "./workspace-sidebar-frame";

export function WorkspaceNavMenu() {
  const { openSettings } = useSettingsDialog();
  const isSidebarOpen = useWorkspaceSidebarExpanded();
  const { t } = useI18n();
  const label = t.workspace.settingsAndMore;

  return (
    <SidebarMenu className="w-full">
      <SidebarMenuItem>
        <SidebarMenuButton
          size="lg"
          onClick={() => {
            openSettings("appearance");
          }}
          tooltip={isSidebarOpen ? undefined : label}
          aria-label={isSidebarOpen ? undefined : label}
        >
          {isSidebarOpen ? (
            <div className="text-muted-foreground flex w-full items-center gap-2 text-left text-sm">
              <SettingsIcon className="size-4" />
              <span>{label}</span>
            </div>
          ) : (
            <div className="flex size-full items-center justify-center">
              <SettingsIcon className="text-muted-foreground size-4" />
            </div>
          )}
        </SidebarMenuButton>
      </SidebarMenuItem>
    </SidebarMenu>
  );
}

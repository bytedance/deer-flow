import { afterEach, describe, expect, it, rs } from "@rstest/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";

import { WorkspaceNavMenu } from "@/components/workspace/workspace-nav-menu";
import { enUS } from "@/core/i18n/locales/en-US";

const openSettings = rs.fn();
let sidebarOpen = true;

rs.mock("@/components/ui/sidebar", () => ({
  SidebarMenu: ({ children }: { children: ReactNode }) => <ul>{children}</ul>,
  SidebarMenuItem: ({ children }: { children: ReactNode }) => (
    <li>{children}</li>
  ),
  SidebarMenuButton: ({
    children,
    tooltip: _tooltip,
    ...props
  }: React.ComponentProps<"button"> & { tooltip?: unknown }) => (
    <button type="button" {...props}>
      {children}
    </button>
  ),
}));
rs.mock("@/components/workspace/settings", () => ({
  useSettingsDialog: () => ({ openSettings }),
}));
rs.mock("@/components/workspace/workspace-sidebar-frame", () => ({
  useWorkspaceSidebarExpanded: () => sidebarOpen,
}));
rs.mock("@/core/i18n/hooks", () => ({ useI18n: () => ({ t: enUS }) }));

afterEach(() => {
  cleanup();
  openSettings.mockReset();
  sidebarOpen = true;
});

describe("WorkspaceNavMenu", () => {
  it("opens the settings dialog directly from the settings button", () => {
    render(<WorkspaceNavMenu />);

    const button = screen.getByRole("button", {
      name: enUS.workspace.settingsAndMore,
    });
    expect(button.textContent).toContain(enUS.workspace.settingsAndMore);
    fireEvent.click(button);
    expect(openSettings).toHaveBeenCalledWith("appearance");
  });

  it("does not render external links or an About entry", () => {
    render(<WorkspaceNavMenu />);

    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByText(enUS.workspace.about)).toBeNull();
    expect(screen.queryByText(enUS.workspace.visitGithub)).toBeNull();
    expect(screen.queryByText(enUS.workspace.reportIssue)).toBeNull();
    expect(screen.queryByText(enUS.workspace.contactUs)).toBeNull();
    expect(screen.queryByText(enUS.workspace.officialWebsite)).toBeNull();
  });

  it("keeps an accessible label when the sidebar is collapsed", () => {
    sidebarOpen = false;
    render(<WorkspaceNavMenu />);

    const button = screen.getByRole("button", {
      name: enUS.workspace.settingsAndMore,
    });
    expect(button.textContent).not.toContain(enUS.workspace.settingsAndMore);
    fireEvent.click(button);
    expect(openSettings).toHaveBeenCalledWith("appearance");
  });
});

"use client";

import {
  BotIcon,
  BellIcon,
  CableIcon,
  BrainIcon,
  PaletteIcon,
  UserCogIcon,
  UsersRoundIcon,
  UserIcon,
} from "lucide-react";
import dynamic from "next/dynamic";
import { useEffect, useMemo, useState } from "react";

import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { ScrollArea } from "@/components/ui/scroll-area";
import { useAuth } from "@/core/auth/AuthProvider";
import { useI18n } from "@/core/i18n/hooks";
import { cn } from "@/lib/utils";

function SettingsPageLoading() {
  return (
    <p role="status" className="text-muted-foreground py-8 text-center text-sm">
      Loading…
    </p>
  );
}

const AccountSettingsPage = dynamic(
  () =>
    import("./account-settings-page").then(
      (module) => module.AccountSettingsPage,
    ),
  { loading: SettingsPageLoading },
);
const AppearanceSettingsPage = dynamic(
  () =>
    import("./appearance-settings-page").then(
      (module) => module.AppearanceSettingsPage,
    ),
  { loading: SettingsPageLoading },
);
const ChannelsSettingsPage = dynamic(
  () =>
    import("./channels-settings-page").then(
      (module) => module.ChannelsSettingsPage,
    ),
  { loading: SettingsPageLoading },
);
const MemorySettingsPage = dynamic(
  () =>
    import("./memory-settings-page").then(
      (module) => module.MemorySettingsPage,
    ),
  { loading: SettingsPageLoading },
);
const NotificationSettingsPage = dynamic(
  () =>
    import("./notification-settings-page").then(
      (module) => module.NotificationSettingsPage,
    ),
  { loading: SettingsPageLoading },
);
const SubagentSettingsPage = dynamic(
  () =>
    import("./subagent-settings-page").then(
      (module) => module.SubagentSettingsPage,
    ),
  { loading: SettingsPageLoading },
);
const ModelSettingsPage = dynamic(
  () =>
    import("./model-settings-page").then((module) => module.ModelSettingsPage),
  { loading: SettingsPageLoading },
);
const UserSettingsPage = dynamic(
  () =>
    import("./user-settings-page").then((module) => module.UserSettingsPage),
  { loading: SettingsPageLoading },
);
export type SettingsSection =
  | "models"
  | "users"
  | "account"
  | "appearance"
  | "channels"
  | "memory"
  | "subagents"
  | "notification"
  /** @deprecated Legacy deep links still pass "about"; it falls back to appearance. */
  | "about";

function normalizeSettingsSection(section: SettingsSection): SettingsSection {
  return section === "about" ? "appearance" : section;
}

type SettingsDialogProps = React.ComponentProps<typeof Dialog> & {
  defaultSection?: SettingsSection;
};

export function SettingsDialog(props: SettingsDialogProps) {
  const { defaultSection = "appearance", ...dialogProps } = props;
  const { t } = useI18n();
  const { user } = useAuth();
  const isAdmin = user?.system_role === "admin";
  const [activeSection, setActiveSection] = useState<SettingsSection>(() =>
    normalizeSettingsSection(defaultSection),
  );

  useEffect(() => {
    // When opening the dialog, ensure the active section follows the caller's intent.
    if (dialogProps.open) {
      setActiveSection(normalizeSettingsSection(defaultSection));
    }
  }, [defaultSection, dialogProps.open]);

  const sections = useMemo(() => {
    const items: {
      id: SettingsSection;
      label: string;
      icon: typeof BotIcon;
    }[] = [
      { id: "models", label: t.settings.sections.models, icon: BotIcon },
      {
        id: "users",
        label: t.settings.sections.users,
        icon: UserCogIcon,
      },
      {
        id: "account",
        label: t.settings.sections.account,
        icon: UserIcon,
      },
      {
        id: "appearance",
        label: t.settings.sections.appearance,
        icon: PaletteIcon,
      },
      {
        id: "notification",
        label: t.settings.sections.notification,
        icon: BellIcon,
      },
      {
        id: "channels",
        label: t.settings.sections.channels,
        icon: CableIcon,
      },
      {
        id: "memory",
        label: t.settings.sections.memory,
        icon: BrainIcon,
      },
      {
        id: "subagents",
        label: t.settings.sections.subagents,
        icon: UsersRoundIcon,
      },
    ];
    // User management, channels and subagents are admin-only, so the entry
    // points are hidden from other roles; the pages still guard independently
    // in case a stale dialog store ever activates one of these sections.
    return isAdmin
      ? items
      : items.filter(
          (item) =>
            item.id !== "users" &&
            item.id !== "channels" &&
            item.id !== "subagents",
        );
  }, [
    isAdmin,
    t.settings.sections.models,
    t.settings.sections.users,
    t.settings.sections.account,
    t.settings.sections.appearance,
    t.settings.sections.channels,
    t.settings.sections.memory,
    t.settings.sections.subagents,
    t.settings.sections.notification,
  ]);
  // A `?settings=<section>` deep link (or a stale dialog store) can activate
  // a section this user's nav does not offer — e.g. user management for a
  // non-admin — so fall back to the first available section instead of
  // rendering a panel with no highlighted entry. The base list above is
  // non-empty, so the fallback itself always resolves.
  const normalizedActive = normalizeSettingsSection(activeSection);
  const activeId = sections.some((section) => section.id === normalizedActive)
    ? normalizedActive
    : sections[0]!.id;
  return (
    <Dialog
      {...dialogProps}
      onOpenChange={(open) => props.onOpenChange?.(open)}
    >
      <DialogContent
        className="flex h-[75vh] max-h-[calc(100vh-2rem)] flex-col sm:max-w-5xl md:max-w-6xl"
        aria-describedby={undefined}
      >
        <DialogHeader className="gap-1">
          <DialogTitle>{t.settings.title}</DialogTitle>
          <p className="text-muted-foreground text-sm">
            {t.settings.description}
          </p>
        </DialogHeader>
        <div className="grid min-h-0 flex-1 gap-4 md:grid-cols-[220px_minmax(0,1fr)]">
          <nav className="bg-sidebar min-h-0 overflow-y-auto rounded-lg border p-2">
            <ul className="space-y-1 pr-1">
              {sections.map(({ id, label, icon: Icon }) => {
                const active = activeId === id;
                return (
                  <li key={id}>
                    <button
                      type="button"
                      onClick={() => setActiveSection(id)}
                      className={cn(
                        "flex w-full items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors",
                        active
                          ? "bg-primary text-primary-foreground shadow-sm"
                          : "text-muted-foreground hover:bg-muted hover:text-foreground",
                      )}
                    >
                      <Icon className="size-4" />
                      <span>{label}</span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </nav>
          <ScrollArea className="h-full min-h-0 rounded-lg border">
            <div className="space-y-8 p-6">
              {activeId === "models" && <ModelSettingsPage />}
              {activeId === "users" && <UserSettingsPage />}
              {activeId === "account" && <AccountSettingsPage />}
              {activeId === "appearance" && <AppearanceSettingsPage />}
              {activeId === "memory" && <MemorySettingsPage />}
              {activeId === "subagents" && <SubagentSettingsPage />}
              {activeId === "notification" && <NotificationSettingsPage />}
              {activeId === "channels" && <ChannelsSettingsPage />}
            </div>
          </ScrollArea>
        </div>
      </DialogContent>
    </Dialog>
  );
}

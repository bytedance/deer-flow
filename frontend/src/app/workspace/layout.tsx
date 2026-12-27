import "katex/dist/katex.min.css";
import "streamdown/styles.css";

import { redirect } from "next/navigation";

import { GatewayOfflineFallback } from "@/components/workspace/gateway-offline-fallback";
import { WorkspaceLoginRedirect } from "@/components/workspace/workspace-login-redirect";
import { isAuthDisabledMode } from "@/core/auth/auth-disabled-user";
import { AuthProvider } from "@/core/auth/AuthProvider";
import { getServerSideUser } from "@/core/auth/server";
import { ACCOUNT_DISABLED_LOGIN_URL, assertNever } from "@/core/auth/types";
import { BotDeskProvider } from "@/core/bots/use-bot-desk-url";
import { I18nProvider } from "@/core/i18n/context";
import { detectLocaleServer } from "@/core/i18n/server";

import { WorkspaceContent } from "./workspace-content";

export const dynamic = "force-dynamic";

export default async function WorkspaceLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  const locale = await detectLocaleServer();
  const result = await getServerSideUser();

  const deskMode = isAuthDisabledMode()
    ? "local"
    : process.env.DEER_FLOW_INTERNAL_BOT_DESK_URL?.trim()
      ? "owner"
      : null;

  let content: React.ReactNode;

  switch (result.tag) {
    case "authenticated": {
      content = (
        <AuthProvider initialUser={result.user}>
          <BotDeskProvider value={deskMode}>
            <WorkspaceContent>{children}</WorkspaceContent>
          </BotDeskProvider>
        </AuthProvider>
      );
      break;
    }
    case "needs_setup":
      redirect("/setup");
    case "system_setup_required":
      redirect("/setup");
    case "unauthenticated":
      // Not redirect(): a layout cannot read the request URL, so the browser
      // carries the page it is on into `next`.
      content = <WorkspaceLoginRedirect />;
      break;
    case "account_disabled":
      // The login page renders the disabled-account reason from the error
      // param instead of a plain sign-in form the user cannot complete.
      redirect(ACCOUNT_DISABLED_LOGIN_URL);
    case "gateway_unavailable":
      // GatewayOfflineFallback supplies the AuthProvider; WorkspaceContent
      // already mounts the banner inside its sidebar layout, so renderBanner
      // stays false here to avoid double-mounting.
      content = (
        <GatewayOfflineFallback>
          <BotDeskProvider value={deskMode}>
            <WorkspaceContent gatewayUnavailable>{children}</WorkspaceContent>
          </BotDeskProvider>
        </GatewayOfflineFallback>
      );
      break;
    case "config_error":
      throw new Error(result.message);
    default:
      assertNever(result);
  }

  return <I18nProvider initialLocale={locale}>{content}</I18nProvider>;
}

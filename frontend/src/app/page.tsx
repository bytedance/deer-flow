import { redirect } from "next/navigation";

import { LandingPageClient } from "@/components/landing/landing-page-client";
import { getServerSideUser } from "@/core/auth/server";
import { ACCOUNT_DISABLED_LOGIN_URL, assertNever } from "@/core/auth/types";
import { isStaticWebsiteOnly } from "@/core/static-mode";

// Auth/setup state must be resolved per-request, never statically cached,
// otherwise first-boot installs would always render the landing page.
// In static-website mode there is no auth check, so the landing stays a
// prerendered static page instead of per-request SSR. Next.js infers the
// rendering mode from the dynamic APIs actually used at build time:
// the full deployment calls cookies() (via getServerSideUser) and is
// rendered per-request, while the static-website build never reaches
// cookies() because isStaticWebsiteOnly() is true at build time (the
// flag is set in the build environment), so Next prerenders "/" as
// static HTML.

export default async function LandingPage() {
  // The marketing landing page is intended for the official static website
  // deployment (NEXT_PUBLIC_STATIC_WEBSITE_ONLY=true). For full deployments
  // that ship with a backend, route the visitor straight into the app
  // instead of showing what looks like the official website (#3909).
  if (!isStaticWebsiteOnly()) {
    const result = await getServerSideUser();
    switch (result.tag) {
      case "authenticated":
        redirect("/workspace");
      case "needs_setup":
      case "system_setup_required":
        redirect("/setup");
      case "unauthenticated":
      case "gateway_unavailable":
        redirect("/login");
      case "account_disabled":
        redirect(ACCOUNT_DISABLED_LOGIN_URL);
      case "config_error":
        // Configuration is broken — never fall through to the official-looking
        // marketing page in a non-static deployment. Match the app layouts:
        // surface the error so it is diagnosable instead of silently serving
        // the landing page (#3909).
        throw new Error(result.message);
      default:
        assertNever(result);
    }
  }

  return <LandingPageClient />;
}

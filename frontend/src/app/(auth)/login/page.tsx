"use client";

import { CircleAlertIcon } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useEffect, useContext, useState } from "react";

import { AuthErrorAlert, AuthShell } from "@/components/auth/auth-shell";
import { PasswordInput } from "@/components/auth/password-input";
import { RememberSessionOption } from "@/components/auth/remember-session-option";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { AuthDisabledContext, useAuth } from "@/core/auth/AuthProvider";
import { isValidEmail } from "@/core/auth/email";
import { resolveAuthNextPath } from "@/core/auth/next-path";
import {
  loadRememberLoginPreference,
  saveRememberLoginPreference,
} from "@/core/auth/remember-login";
import {
  canCreateRegularAccount,
  fetchSetupStatus,
  type SetupStatusResponse,
} from "@/core/auth/setup";
import { parseAuthError } from "@/core/auth/types";
import { useI18n } from "@/core/i18n/hooks";
import type { Translations } from "@/core/i18n/locales/types";
import { cn } from "@/lib/utils";

/** The message for a `?error=` code, or the generic failure. */
function loginErrorMessage(t: Translations, code: string) {
  // The code comes from the URL, so only the table's own keys name a message.
  // An inherited key such as `__proto__` or `constructor` resolves to an
  // object or a function instead. The page renders the object, and
  // `useState` calls the function as an initializer; both can crash the page.
  return Object.hasOwn(t.login.errors, code)
    ? t.login.errors[code as keyof typeof t.login.errors]
    : t.login.authFailed;
}

export default function LoginPage() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { isAuthenticated } = useAuth();
  const { t } = useI18n();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [rememberMe, setRememberMe] = useState(true);
  const [isLogin, setIsLogin] = useState(true);
  const [setupStatus, setSetupStatus] = useState<SetupStatusResponse | null>(
    null,
  );
  const [setupStatusPhase, setSetupStatusPhase] = useState<
    "checking" | "ready" | "unavailable"
  >("checking");
  const [setupStatusAttempt, setSetupStatusAttempt] = useState(0);

  // Extract error from query params (e.g., ?error=sso_failed)
  const errorParam = searchParams.get("error");
  // Direct auth-page entry with a suspended session: the layout hands the
  // SSR account_disabled verdict down through context — the only place the
  // reason is known before a (deliberately generic) login attempt.
  const ssrDisabled = useContext(AuthDisabledContext);
  const [error, setError] = useState(
    errorParam
      ? loginErrorMessage(t, errorParam)
      : ssrDisabled
        ? t.login.errors.account_disabled
        : "",
  );
  const [loading, setLoading] = useState(false);

  // Get next parameter for validated redirect
  const nextParam = searchParams.get("next");
  const redirectPath = resolveAuthNextPath(nextParam);
  const regularSignupAllowed = canCreateRegularAccount({
    // A failed probe must not expose registration while the system's setup
    // state is unknown. Existing users can still sign in normally.
    checked: setupStatusPhase === "ready",
    status: setupStatus,
  });
  const systemNeedsAdminSetup = setupStatus?.needs_setup === true;
  const showSetupStatusUnavailable =
    setupStatusPhase === "unavailable" ||
    (setupStatusAttempt > 0 && setupStatusPhase === "checking");

  // Redirect if already authenticated. Replace, so Back does not return to a
  // sign-in page that immediately redirects again.
  useEffect(() => {
    if (isAuthenticated) {
      router.replace(redirectPath);
    }
  }, [isAuthenticated, redirectPath, router]);

  useEffect(() => {
    const preference = loadRememberLoginPreference();
    setRememberMe(preference.rememberMe);
    if (preference.email) {
      setEmail(preference.email);
    }
  }, []);

  // Fetch setup state independently so retrying a slow Gateway does not also
  // refetch unrelated auth-provider configuration.
  useEffect(() => {
    let cancelled = false;
    setSetupStatusPhase("checking");

    void fetchSetupStatus()
      .then((data) => {
        if (cancelled) return;
        setSetupStatus(data);
        setSetupStatusPhase("ready");
        if (data.needs_setup) {
          setIsLogin(true);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setSetupStatus(null);
          setSetupStatusPhase("unavailable");
        }
      });

    return () => {
      cancelled = true;
    };
  }, [setupStatusAttempt]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError("");

    if (!isLogin && !regularSignupAllowed) {
      setError(t.login.adminSetupRequiredDescription);
      return;
    }

    // The form is `noValidate`, so the browser no longer rejects addresses
    // its `type="email"` rule dislikes (e.g. a non-ASCII local part, which
    // the backend accepts — #7488). Apply the permissive JS check instead.
    const address = email.trim();
    if (!isValidEmail(address)) {
      setError(t.login.errors.invalid_email);
      return;
    }

    if (password.length < (isLogin ? 6 : 8)) {
      setError(
        isLogin
          ? t.login.errors.password_too_short
          : t.login.errors.registration_password_too_short,
      );
      return;
    }

    setLoading(true);
    try {
      const endpoint = isLogin
        ? "/api/v1/auth/login/local"
        : "/api/v1/auth/register";
      const body = isLogin
        ? new URLSearchParams({
            password,
            remember_me: String(rememberMe),
            username: address,
          })
        : JSON.stringify({ email: address, password, remember_me: rememberMe });

      const headers: HeadersInit = isLogin
        ? { "Content-Type": "application/x-www-form-urlencoded" }
        : { "Content-Type": "application/json" };

      const res = await fetch(endpoint, {
        method: "POST",
        headers,
        body,
        credentials: "include", // Important: include HttpOnly cookie
      });

      if (!res.ok) {
        const data = await res.json();
        const authError = parseAuthError(data);
        // account_disabled is the one code with user-facing copy of its own
        // (#4063 gap 3): the backend message is not localized. Login-only:
        // sign-up keeps the backend message verbatim so a suspended
        // account's email cannot be probed through the register surface.
        setError(
          isLogin && authError.code === "account_disabled"
            ? t.login.errors.account_disabled
            : authError.message,
        );
        return;
      }

      saveRememberLoginPreference({ email: address, rememberMe });

      // Both login and register set a cookie — redirect to workspace
      router.push(redirectPath);
    } catch {
      setError(t.login.networkError);
    } finally {
      setLoading(false);
    }
  };

  // A signed-in session is already on its way to `redirectPath` (see the
  // effect above), so it never sees the sign-in form.
  if (isAuthenticated) {
    return (
      <AuthShell contentClassName="text-center">
        <p className="text-muted-foreground text-sm">{t.login.pleaseWait}</p>
      </AuthShell>
    );
  }

  const switchMode = (nextIsLogin: boolean) => {
    setIsLogin(nextIsLogin);
    setError("");
  };

  const tabClassName = (active: boolean) =>
    cn(
      "focus-visible:ring-ring/50 inline-flex h-9 items-center justify-center rounded-lg text-sm font-medium transition-colors focus-visible:ring-2 focus-visible:outline-none disabled:cursor-not-allowed disabled:opacity-50",
      active
        ? "bg-background text-foreground shadow-sm"
        : "text-muted-foreground hover:text-foreground",
    );

  return (
    <AuthShell>
      <div className="text-center">
        <h1 className="text-foreground font-serif text-2xl tracking-[-0.02em]">
          {isLogin ? t.login.signInTitle : t.login.createAccountTitle}
        </h1>
      </div>

      <div
        role="tablist"
        aria-label={isLogin ? t.login.tabLogin : t.login.tabRegister}
        className="bg-muted/60 border-border/60 grid grid-cols-2 gap-1 rounded-xl border p-1"
      >
        <button
          type="button"
          role="tab"
          aria-selected={isLogin}
          onClick={() => {
            if (!isLogin) switchMode(true);
          }}
          className={tabClassName(isLogin)}
        >
          {t.login.tabLogin}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={!isLogin}
          disabled={!regularSignupAllowed}
          onClick={() => {
            if (isLogin) switchMode(false);
          }}
          className={tabClassName(!isLogin)}
        >
          {t.login.tabRegister}
        </button>
      </div>

      {showSetupStatusUnavailable && (
        <div
          role="status"
          aria-live="polite"
          className="border-run-attention/30 bg-run-attention/10 rounded-xl border p-3.5 text-sm"
        >
          <div className="flex items-start gap-2.5">
            <CircleAlertIcon
              className="text-run-attention mt-0.5 size-4 shrink-0"
              aria-hidden="true"
            />
            <div className="min-w-0">
              <p className="font-medium">{t.login.serviceUnavailableTitle}</p>
              <p className="text-muted-foreground mt-1 text-xs leading-5">
                {t.login.serviceUnavailableDescription}
              </p>
            </div>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="mt-3"
            disabled={setupStatusPhase === "checking"}
            onClick={() => {
              setSetupStatusPhase("checking");
              setSetupStatusAttempt((attempt) => attempt + 1);
            }}
          >
            {setupStatusPhase === "checking"
              ? t.login.pleaseWait
              : t.login.retry}
          </Button>
        </div>
      )}

      {systemNeedsAdminSetup && (
        <div className="border-primary/25 bg-primary/5 rounded-xl border p-3.5 text-sm">
          <p className="font-medium">{t.login.adminSetupRequiredTitle}</p>
          <p className="text-muted-foreground mt-1 text-xs leading-5">
            {t.login.adminSetupRequiredDescription}
          </p>
          <Link
            href="/setup"
            className="text-primary mt-2 inline-flex items-center gap-1 text-sm font-medium hover:underline"
          >
            {t.login.createAdminAccount}
          </Link>
        </div>
      )}

      <form onSubmit={handleSubmit} noValidate className="space-y-3">
        <div className="flex flex-col gap-1.5">
          <label htmlFor="email" className="text-sm font-medium">
            {t.login.email}
          </label>
          <Input
            id="email"
            type="email"
            autoComplete="email"
            inputMode="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder={t.login.emailPlaceholder}
            required
          />
        </div>
        <div className="flex flex-col gap-1.5">
          <label htmlFor="password" className="text-sm font-medium">
            {t.login.password}
          </label>
          <PasswordInput
            id="password"
            autoComplete={isLogin ? "current-password" : "new-password"}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder={t.login.passwordPlaceholder}
            required
            minLength={isLogin ? 6 : 8}
            aria-describedby={!isLogin ? "password-min-length-hint" : undefined}
          />
          {!isLogin && (
            <p
              id="password-min-length-hint"
              className="text-muted-foreground text-xs"
            >
              {t.login.passwordMinLengthHint}
            </p>
          )}
        </div>

        <RememberSessionOption
          checked={rememberMe}
          onCheckedChange={setRememberMe}
        />

        {error && <AuthErrorAlert>{error}</AuthErrorAlert>}

        <Button type="submit" className="w-full" disabled={loading}>
          {loading
            ? t.login.pleaseWait
            : isLogin
              ? t.login.signIn
              : t.login.createAccount}
        </Button>
      </form>
    </AuthShell>
  );
}

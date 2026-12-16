"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { GatewayApiError } from "@/core/api/errors";
import {
  loadAdminUsers,
  loadAssignableRoles,
  type UserAccountUpdate,
  updateUserAccount,
  type AdminUser,
} from "@/core/auth/admin-users";
import { useAuth } from "@/core/auth/AuthProvider";
import { useI18n } from "@/core/i18n/hooks";
import { isStaticWebsiteOnly } from "@/core/static-mode";

import { SettingsSection } from "./settings-section";

export function UserSettingsPage() {
  const { user } = useAuth();
  const { t } = useI18n();
  const text = t.settings.users;
  const client = useQueryClient();
  // The static-website demo user is nominally an admin with no Gateway behind
  // it, so the demo shows the admin-only note instead of a doomed query.
  const canManage = user?.system_role === "admin" && !isStaticWebsiteOnly();
  const users = useQuery({
    queryKey: ["admin-users", user?.id],
    queryFn: ({ signal }) => loadAdminUsers(signal),
    enabled: canManage,
  });
  const roles = useQuery({
    queryKey: ["admin-roles", user?.id],
    queryFn: ({ signal }) => loadAssignableRoles(signal),
    enabled: canManage,
  });
  const [saved, setSaved] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function save(target: AdminUser, update: UserAccountUpdate) {
    setSaved(null);
    setPending(true);
    setError(null);
    try {
      const updated = await updateUserAccount(target.id, update);
      client.setQueryData<AdminUser[]>(["admin-users", user?.id], (rows) =>
        rows?.map((row) => (row.id === updated.id ? updated : row)),
      );
      if (update.system_role) setSaved(target.id);
      await client.invalidateQueries({ queryKey: ["admin-users"] });
    } catch (err) {
      // The Gateway's own detail text (the last-active-admin 409 in
      // particular) is the most actionable message available; anything
      // else (network failure, a malformed 200 body failing the schema)
      // falls back to the localized copy instead of a raw exception blob.
      setError(
        err instanceof GatewayApiError && err.message
          ? err.message
          : text.updateFailed,
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <SettingsSection title={text.title} description={text.description}>
      {!canManage ? (
        <p>{text.adminOnly}</p>
      ) : (
        <div className="space-y-4">
          <div className="flex gap-2">
            <Button
              variant="outline"
              disabled={pending || users.isFetching || roles.isFetching}
              onClick={() => {
                setError(null);
                void users.refetch();
                void roles.refetch();
              }}
            >
              {text.reload}
            </Button>
          </div>
          {roles.error && !users.error && (
            <p role="alert" className="text-destructive text-sm">
              {text.rolesFailed}
            </p>
          )}
          {users.isLoading && <p role="status">{text.loading}</p>}
          {(users.error ?? error) && (
            // One region, one verdict: a failed list load outranks a stale
            // toggle error; react-query clears `users.error` on a successful
            // refetch, so the banners cannot stack.
            <div role="alert" className="text-sm text-red-500">
              <p>{users.error ? text.failed : error}</p>
            </div>
          )}
          {users.data?.length === 0 && <p>{text.empty}</p>}
          <ul className="space-y-3">
            {users.data?.map((row) => (
              <li
                key={row.id}
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border p-4"
              >
                <div className="min-w-0 break-all">
                  <p className="font-medium">{row.email}</p>
                  <p className="text-muted-foreground text-sm">
                    {text.role}:{" "}
                    {Object.hasOwn(text.roleNames, row.system_role)
                      ? text.roleNames[row.system_role]
                      : row.system_role}{" "}
                    · {row.disabled ? text.disabled : text.active}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {row.id !== user?.id && roles.data && !roles.error && (
                    <RoleEditor
                      key={row.system_role}
                      row={row}
                      roles={roles.data}
                      pending={pending}
                      saved={saved === row.id}
                      onSave={(role) => void save(row, { system_role: role })}
                    />
                  )}
                  <Button
                    variant="outline"
                    disabled={pending}
                    onClick={() => void save(row, { disabled: !row.disabled })}
                  >
                    {row.disabled ? text.enable : text.disable}
                  </Button>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </SettingsSection>
  );
}

function RoleEditor({
  row,
  roles,
  pending,
  saved,
  onSave,
}: {
  row: AdminUser;
  roles: string[];
  pending: boolean;
  saved: boolean;
  onSave: (role: string) => void;
}) {
  const { t } = useI18n();
  const text = t.settings.users;
  const [role, setRole] = useState(row.system_role);
  const assignableRoles = roles.filter((value) => value !== "user");
  const options = assignableRoles.includes(role)
    ? assignableRoles
    : [role, ...assignableRoles];
  return (
    <>
      <select
        className="border-input bg-background text-foreground focus-visible:ring-ring h-9 max-w-full rounded-md border px-2 text-sm focus-visible:ring-2"
        aria-label={text.role + " · " + row.email}
        disabled={pending}
        value={role}
        onChange={(event) => setRole(event.target.value)}
      >
        {options.map((value) => (
          <option
            key={value}
            value={value}
            disabled={!assignableRoles.includes(value)}
          >
            {Object.hasOwn(text.roleNames, value)
              ? text.roleNames[value]
              : value}
          </option>
        ))}
      </select>
      {role !== row.system_role ? (
        <Button
          disabled={pending || !assignableRoles.includes(role)}
          onClick={() => onSave(role)}
        >
          {text.saveRole}
        </Button>
      ) : (
        saved && (
          <span role="status" className="text-muted-foreground text-sm">
            {text.roleSaved}
          </span>
        )
      )}
    </>
  );
}

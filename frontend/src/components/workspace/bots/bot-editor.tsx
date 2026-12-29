import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  type Bot,
  catalogKey,
  deleteBot,
  getOptions,
  hideIfDenied,
  isDenied,
  isStaleProfile,
  type Options,
  type Policy,
  saveBot,
  skillIds,
} from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

import { AvatarPicker } from "./bot-avatar";
import { CatalogPicker, ModelPicker, unavailable } from "./bot-catalog";

type Props = { url: string; bot?: Bot };
export const home = "/workspace/bots";
export const conversation = (id: string) =>
  home + "?bot=" + encodeURIComponent(id);

export function RemoveBot({ url, bot }: { url: string; bot: Bot }) {
  const {
    t: { bots },
  } = useI18n();
  const [confirm, setConfirm] = useState(false);
  const router = useRouter();
  const client = useQueryClient();
  const remove = useMutation({
    mutationFn: () => deleteBot(url, bot),
    retry: false,
    onError: (error) => hideIfDenied(client, url, error),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: catalogKey(url) });
    },
  });
  return (
    <div className="space-y-3 border-t py-5">
      {confirm ? (
        <>
          <p className="font-medium wrap-anywhere">
            {bots.remove}: {bot.display_name || bot.bot}
          </p>
          <p className="text-muted-foreground text-sm">{bots.warning}</p>
          <div className="flex gap-2">
            <Button
              variant="outline"
              disabled={remove.isPending}
              onClick={() => setConfirm(false)}
            >
              {bots.cancel}
            </Button>
            <Button
              variant="destructive"
              disabled={remove.isPending}
              onClick={() =>
                remove.mutate(undefined, {
                  onSuccess: () => router.replace(home),
                })
              }
            >
              {bots.confirm}
            </Button>
          </div>
        </>
      ) : (
        <Button
          variant="outline"
          className="text-destructive"
          onClick={() => setConfirm(true)}
        >
          {bots.remove}
        </Button>
      )}
      {remove.isError && <p role="alert">{bots.deleteFailed}</p>}
    </div>
  );
}

function Choices<Item extends string>({
  items,
  value,
  onChange,
  title,
  hint,
}: {
  items: readonly (Item &
    (Policy["tools"][number] | (typeof skillIds)[number]))[];
  value: Item[];
  onChange: (items: Item[]) => void;
  title: string;
  hint: string;
}) {
  const {
    t: { bots },
  } = useI18n();
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">{title}</legend>
      <p className="text-muted-foreground text-sm">{hint}</p>
      <div className="grid gap-2 sm:grid-cols-2">
        {items.map((item) => (
          <label
            key={item}
            className="flex items-center gap-2 rounded-md border p-3 text-sm"
          >
            <input
              type="checkbox"
              checked={value.includes(item)}
              onChange={(event) =>
                onChange(
                  event.target.checked
                    ? [...value, item]
                    : value.filter((entry) => entry !== item),
                )
              }
            />
            {bots[item]}
          </label>
        ))}
      </div>
    </fieldset>
  );
}

function Profile({
  url,
  bot,
  opened,
  options,
  stale,
  onReload,
}: {
  opened?: Bot;
  options: Options;
  stale: boolean;
  onReload: (current: Bot) => void;
} & Props) {
  const {
    t: { bots },
  } = useI18n();
  const router = useRouter();
  const client = useQueryClient();
  const [name, setName] = useState(
    opened ? opened.display_name || opened.bot : "",
  );
  const [instructions, setInstructions] = useState(opened?.instructions ?? "");
  const [busy, setBusy] = useState(false);
  const [policy, setPolicy] = useState<Policy>(
    () =>
      opened?.policy ?? {
        avatar: "bot",
        model: "default",
        skills: [],
        tools: options.tools.filter(
          (tool) => !!opened || !(tool === "bash" || tool === "external_write"),
        ),
      },
  );
  const save = useMutation({
    mutationFn: () =>
      saveBot(url, name.trim(), instructions.trim(), policy, opened),
    retry: false,
    onError: (error) => hideIfDenied(client, url, error),
    onSettled: (_result, error) => {
      if (!bot && isDenied(url, error)) return;
      return client.invalidateQueries({ queryKey: catalogKey(url) });
    },
  });
  const reload = useMutation({
    mutationFn: async () => {
      const queryKey = catalogKey(url);
      await client.refetchQueries({ queryKey }, { throwOnError: true });
      return client
        .getQueryData<Bot[] | null>(queryKey)
        ?.find((item) => item.bot === opened?.bot && !item.deleting);
    },
    retry: false,
    onSuccess: (current) => {
      if (current) onReload(current);
    },
  });
  const rejected = isStaleProfile(save.error);
  const conflict =
    rejected ||
    (!save.isPending &&
      !save.isSuccess &&
      bot?.config_version !== opened?.config_version);
  const unversioned = !!opened && !opened.config_version && !conflict;
  const blocked = bot?.phase === "blocked";
  const locked =
    !!bot && bot.phase !== "stopped" && !(blocked && bot.editable_blocked);
  const missing = unavailable(policy, options);
  const tooMany = policy.skills.length > 64 || (policy.mcp?.length ?? 0) > 64;
  const removed = [...missing.skills, ...missing.tools, ...missing.mcp];
  const disabled =
    stale ||
    conflict ||
    unversioned ||
    reload.isPending ||
    tooMany ||
    locked ||
    busy ||
    !name.trim() ||
    save.isPending ||
    missing.unverified.length > 0 ||
    missing.model ||
    removed.length > 0;
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (!disabled)
          save.mutate(undefined, {
            onSuccess: (result) => router.replace(conversation(result.bot)),
          });
      }}
    >
      <fieldset className="grid min-w-0 gap-5" disabled={save.isPending}>
        <AvatarPicker
          value={policy.avatar}
          busy={busy}
          setBusy={setBusy}
          onChange={(avatar) =>
            setPolicy((previous) => ({ ...previous, avatar }))
          }
        />
        <label className="grid gap-2 text-sm font-medium">
          {bots.name}
          <Input
            required
            maxLength={64}
            value={name}
            placeholder={bots.example}
            onChange={(event) => setName(event.target.value)}
          />
        </label>
        <label className="grid gap-2 text-sm font-medium">
          {bots.instructions}
          <Textarea
            className="min-h-28"
            maxLength={1500}
            value={instructions}
            placeholder={bots.hint}
            onChange={(event) => setInstructions(event.target.value)}
          />
        </label>
        <p className="text-muted-foreground text-sm">{bots.privacy}</p>
        <ModelPicker
          options={options}
          value={policy.model}
          missing={missing.model || missing.unverified.includes(policy.model)}
          onChange={(model) => setPolicy({ ...policy, model })}
        />
        <Choices
          items={skillIds}
          value={policy.skills}
          title={bots.skills}
          hint={bots.skillHint}
          onChange={(skills) => setPolicy({ ...policy, skills })}
        />
        <CatalogPicker
          kind="marketplace"
          incomplete={options.unavailable.includes("marketplace")}
          unverified={missing.unverifiedSkills}
          items={options.marketplace.map((skill) => ({
            ...skill,
            id: "skill:" + skill.id,
          }))}
          value={policy.skills}
          onChange={(skills) => setPolicy({ ...policy, skills })}
        />
        <Choices
          items={options.tools}
          value={policy.tools}
          title={bots.tools}
          hint={bots.toolHint}
          onChange={(tools) => setPolicy({ ...policy, tools })}
        />
        <CatalogPicker
          kind="mcp"
          incomplete={options.unavailable.includes("mcp")}
          unverified={missing.unverifiedMcp}
          items={options.mcp}
          value={policy.mcp ?? []}
          onChange={(mcp) => setPolicy({ ...policy, mcp })}
        />
        {missing.unverified.length > 0 && (
          <p role="alert" className="text-destructive text-sm wrap-anywhere">
            {bots.unverifiedChoices}: {missing.unverified.join(", ")}
          </p>
        )}
        {(missing.model || removed.length > 0) && (
          <div role="alert" className="text-destructive space-y-2 text-sm">
            <p>{bots.missingChoice}</p>
            {removed.length > 0 && (
              <>
                <p className="wrap-anywhere">{removed.join(", ")}</p>
                <Button
                  type="button"
                  variant="outline"
                  onClick={() =>
                    setPolicy({
                      ...policy,
                      skills: policy.skills.filter(
                        (id) => !missing.skills.includes(id),
                      ),
                      tools: policy.tools.filter(
                        (id) => !missing.tools.includes(id),
                      ),
                      mcp: policy.mcp?.filter(
                        (id) => !missing.mcp.includes(id),
                      ),
                    })
                  }
                >
                  {bots.discardMissing}
                </Button>
              </>
            )}
          </div>
        )}
        {tooMany && (
          <p className="text-destructive text-sm" role="alert">
            {bots.tooMany}
          </p>
        )}
        {blocked ? (
          <p role="alert" className="text-destructive text-sm">
            {bot.editable_blocked ? bots.blockedEditable : bots.blocked}
          </p>
        ) : (
          locked && (
            <p role="status" className="text-muted-foreground text-sm">
              {bots.sleepFirst}
            </p>
          )
        )}
        {save.isError && !rejected && (
          <p role="alert" className="text-destructive text-sm">
            {bot ? bots.saveFailed : bots.failed}
          </p>
        )}
        {unversioned && (
          <p role="alert" className="text-destructive text-sm">
            {bots.versionMissing}
          </p>
        )}
        {conflict && (
          <div role="alert" className="text-destructive space-y-2 text-sm">
            <p>{bots.profileChanged}</p>
            <Button
              type="button"
              variant="outline"
              disabled={reload.isPending}
              onClick={() => reload.mutate()}
            >
              {bots.reloadProfile}
            </Button>
            {reload.isError && <p>{bots.offline}</p>}
          </div>
        )}
        <Button
          className="min-h-11 justify-self-end sm:min-h-9"
          disabled={disabled}
          type="submit"
        >
          {bot
            ? save.isPending
              ? bots.saving
              : bots.save
            : save.isPending
              ? bots.creating
              : bots.create}
        </Button>
      </fieldset>
    </form>
  );
}

export function BotEditor({ url, bot }: Props) {
  const {
    t: { bots },
  } = useI18n();
  const client = useQueryClient();
  const [draft, setDraft] = useState({ opened: bot, reloads: 0 });
  const options = useQuery({
    queryKey: ["bot-options", url],
    queryFn: async ({ signal }) => {
      try {
        return await getOptions(url, signal);
      } catch (error) {
        hideIfDenied(client, url, error);
        throw error;
      }
    },
    retry: false,
    gcTime: 0,
  });
  return (
    <section className="mx-auto w-full max-w-xl space-y-6 py-8">
      <div>
        <h1 className="text-2xl font-semibold">
          {bot ? bots.edit : bots.create}
        </h1>
        <p className="text-muted-foreground mt-2 text-sm">{bots.intro}</p>
      </div>
      {options.isError && (
        <div role="alert">
          {bots.offline}
          <Button variant="outline" onClick={() => void options.refetch()}>
            {bots.retry}
          </Button>
        </div>
      )}
      {options.isPending && <Skeleton className="h-32" />}
      {!options.isError && !!options.data?.unavailable.length && (
        <div role="alert" className="space-y-2 text-sm">
          <p>
            {bots.catalogUnavailable}:{" "}
            {options.data.unavailable
              .map((name) =>
                name === "models" ? bots.deerflowModels : bots[name],
              )
              .join(", ")}
          </p>
          <Button
            variant="outline"
            disabled={options.isFetching}
            onClick={() => void options.refetch()}
          >
            {bots.retry}
          </Button>
        </div>
      )}
      {options.data && (
        <Profile
          key={draft.reloads}
          options={options.data}
          url={url}
          bot={bot}
          opened={draft.opened}
          stale={options.isError}
          onReload={(opened) =>
            setDraft(({ reloads }) => ({ opened, reloads: reloads + 1 }))
          }
        />
      )}
      {bot && <RemoveBot url={url} bot={bot} />}
    </section>
  );
}

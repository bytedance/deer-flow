import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import {
  type Bot,
  deleteBot,
  getOptions,
  type Options,
  type Policy,
  saveBot,
  skillIds,
} from "@/core/bots/api";
import { useI18n } from "@/core/i18n/hooks";

import { AvatarPicker } from "./bot-avatar";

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
    onSuccess: () => router.replace(home),
    onSettled: () => client.invalidateQueries({ queryKey: ["bots", url] }),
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
              onClick={() => remove.mutate()}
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

function Choices<
  Item extends Policy["tools"][number] | Policy["skills"][number],
>({
  items,
  value,
  onChange,
  title,
  hint,
}: {
  items: readonly Item[];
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

function Profile({ url, bot, options }: { options: Options } & Props) {
  const {
    t: { bots },
  } = useI18n();
  const router = useRouter();
  const client = useQueryClient();
  const [name, setName] = useState(bot ? bot.display_name || bot.bot : "");
  const [instructions, setInstructions] = useState(bot?.instructions ?? "");
  const [busy, setBusy] = useState(false);
  const [policy, setPolicy] = useState<Policy>(
    () =>
      bot?.policy ?? {
        avatar: "bot",
        model: "default",
        skills: [],
        tools: options.tools.filter(
          (tool) => !!bot || !(tool === "bash" || tool === "external_write"),
        ),
      },
  );
  const save = useMutation({
    mutationFn: () =>
      saveBot(url, name.trim(), instructions.trim(), policy, bot),
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: ["bots", url] }),
  });
  const running = !!bot && bot.phase !== "stopped";
  const disabled =
    running ||
    busy ||
    !name.trim() ||
    save.isPending ||
    (policy.model === "host" && !options.model);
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
        <label className="grid gap-2 text-sm font-medium">
          {bots.model}
          <select
            className="bg-background h-10 rounded-md border px-2"
            value={policy.model}
            onChange={(event) =>
              setPolicy({
                ...policy,
                model: event.target.value as Policy["model"],
              })
            }
          >
            <option value="default">
              {bots.automatic} · {options.model ?? bots.fixture}
            </option>
            <option value="fixture">{bots.fixture}</option>
            {(!!options.model || policy.model === "host") && (
              <option value="host" disabled={!options.model}>
                {options.model ?? bots.unavailable}
              </option>
            )}
          </select>
        </label>
        <Choices
          items={skillIds}
          value={policy.skills}
          title={bots.skills}
          hint={bots.skillHint}
          onChange={(skills) => setPolicy({ ...policy, skills })}
        />
        <Choices
          items={options.tools}
          value={policy.tools}
          title={bots.tools}
          hint={bots.toolHint}
          onChange={(tools) => setPolicy({ ...policy, tools })}
        />
        {running && (
          <p role="status" className="text-muted-foreground text-sm">
            {bots.sleepFirst}
          </p>
        )}
        {save.isError && (
          <p role="alert" className="text-destructive text-sm">
            {bot ? bots.saveFailed : bots.failed}
          </p>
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
  const options = useQuery({
    queryKey: ["bot-options", url],
    queryFn: ({ signal }) => getOptions(url, signal),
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
      {options.data ? (
        <Profile options={options.data} url={url} bot={bot} />
      ) : options.isPending ? (
        <Skeleton className="h-32" />
      ) : (
        <div role="alert">
          {bots.offline}
          <Button variant="outline" onClick={() => void options.refetch()}>
            {bots.retry}
          </Button>
        </div>
      )}
      {bot && <RemoveBot url={url} bot={bot} />}
    </section>
  );
}

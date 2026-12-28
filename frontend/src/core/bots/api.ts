import type { QueryClient } from "@tanstack/react-query";
import { z } from "zod";

import { readCsrfCookie } from "../api/fetcher";

export const avatars = {
  bot: "🤖",
  fox: "🦊",
  cat: "🐱",
  panda: "🐼",
  owl: "🦉",
  rocket: "🚀",
  star: "⭐",
  leaf: "🌿",
};
export const skillIds = ["summarize", "translate", "plan"] as const;
const tool = z.enum([
  "read_file",
  "write_file",
  "memory_search",
  "memory_add",
  "external_write",
  "bash",
]);
const policy = z.object({
  avatar: z.union([
    z.enum(avatarsKeys()),
    z
      .string()
      .max(16407)
      .regex(/^data:image\/jpeg;base64,[A-Za-z0-9+/]+=*$/),
  ]),
  model: z.union([
    z.enum(["default", "fixture", "host"]),
    z.string().regex(/^deerflow:.+$/),
  ]),
  skills: z.array(z.union([z.enum(skillIds), z.string().regex(/^skill:.+$/)])),
  tools: z.array(tool),
  mcp: z.array(z.string().min(1)).optional(),
});
function avatarsKeys() {
  return Object.keys(avatars) as (keyof typeof avatars)[];
}
const entry = z.object({ id: z.string().min(1), label: z.string().min(1) });
const options = z.object({
  unavailable: z.array(z.enum(["models", "marketplace", "mcp"])).default([]),
  model: z.string().nullable(),
  models: z.array(entry).default([]),
  marketplace: z.array(entry.extend({ description: z.string() })).default([]),
  mcp: z.array(entry.extend({ server: z.string().min(1) })).default([]),
  tools: z.array(tool),
});
export type Policy = z.infer<typeof policy>;
export type Options = z.infer<typeof options>;

const registration = z.object({ bot: z.string(), route: z.string() });
const profile = registration.extend({
  display_name: z.string(),
  instructions: z.string(),
  phase: z.string(),
  editable_blocked: z.boolean().default(false),
  retry_token: z.string().optional(),
  policy: policy.nullable().default(null),
  config_version: z.string().min(1).optional(),
  deleting: z.boolean().default(false),
  held: z.boolean().default(false),
});
const turn = z.object({
  seq: z.number().int().positive(),
  text: z.string(),
  reply: z.string().nullable(),
  run_id: z
    .string()
    .regex(/^[a-zA-Z0-9_-]{1,128}$/)
    .nullish(),
});

export type Bot = z.infer<typeof profile>;

export class BotDeskError extends Error {
  constructor(readonly status: number) {
    super(String(status));
  }
}

export const OWNER_DESK_PATH = "/bot-desk/";

export function isOwnerDesk(url: string): boolean {
  return (
    typeof window !== "undefined" &&
    url.startsWith(window.location.origin + OWNER_DESK_PATH)
  );
}

export function isDenied(url: string, error: unknown): error is BotDeskError {
  return (
    isOwnerDesk(url) &&
    error instanceof BotDeskError &&
    (error.status === 401 || error.status === 403)
  );
}

export const catalogKey = (url: string) => ["bots", url];

export async function readCatalog(url: string, signal: AbortSignal) {
  try {
    return await listBots(url, signal);
  } catch (error) {
    if (isDenied(url, error)) return null;
    throw error;
  }
}

export function hideIfDenied(client: QueryClient, url: string, error: unknown) {
  if (!isDenied(url, error)) return;
  const queryKey = catalogKey(url);
  void client.cancelQueries({ queryKey });
  client.setQueryData(queryKey, null);
}

export async function requestDesk(
  url: string,
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<Response> {
  const owner = isOwnerDesk(url);
  return fetch(url, {
    method: "POST",
    credentials: owner ? "same-origin" : "omit",
    redirect: "error",
    referrerPolicy: "no-referrer",
    headers: {
      "Content-Type": "application/json",
      ...(owner ? { "X-CSRF-Token": readCsrfCookie() ?? "" } : {}),
    },
    body: JSON.stringify(body),
    signal,
  });
}

export async function postToDesk(
  url: string,
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<Response> {
  const response = await requestDesk(url, body, signal);
  if (!response.ok) throw new BotDeskError(response.status);
  return response;
}

async function post(
  url: string,
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<unknown> {
  return (await postToDesk(url, body, signal)).json();
}

export async function listBots(url: string, signal: AbortSignal) {
  return profile.array().parse(await post(url + "/bots", {}, signal));
}

export async function getOptions(url: string, signal: AbortSignal) {
  return options.parse(await post(url + "/options", {}, signal));
}

export async function deleteBot(url: string, { bot, route }: Bot) {
  return z
    .object({ deleting: z.literal(bot) })
    .parse(await post(url + "/delete", { bot, route }));
}

export async function retryBot(url: string, { bot, route, retry_token }: Bot) {
  if (!retry_token) throw new BotDeskError(409);
  return z
    .object({ retrying: z.literal(bot) })
    .parse(
      await post(
        url + "/retry",
        { bot, route, retry_token },
        AbortSignal.timeout(15000),
      ),
    );
}

export function isStaleProfile(error: unknown): boolean {
  return error instanceof BotDeskError && error.status === 412;
}

export async function saveBot(
  url: string,
  displayName: string,
  instructions: string,
  settings: Policy,
  opened?: Bot,
) {
  if (opened && !opened.config_version) throw new BotDeskError(409);
  const identity = opened
    ? {
        bot: opened.bot,
        route: opened.route,
        config_version: opened.config_version,
      }
    : {};
  return registration.parse(
    await post(url + (opened ? "/update" : "/create"), {
      ...identity,
      display_name: displayName,
      instructions,
      policy: settings,
    }),
  );
}

export async function history(
  url: string,
  { bot, route }: Bot,
  signal: AbortSignal,
) {
  return turn
    .array()
    .parse(await post(url + "/history", { bot, route }, signal));
}

export async function handoff(
  url: string,
  target: Pick<Bot, "bot" | "route" | "display_name">,
  id: string,
  text: string,
  signal: AbortSignal,
) {
  const { bot, route, display_name } = target;
  return z
    .object({ bot: z.string(), seq: z.number().int().positive() })
    .parse(
      await post(
        url + "/handoff",
        { bot, route, display_name, id, text },
        signal,
      ),
    );
}

export async function sendMessage(
  url: string,
  { bot, route }: Bot,
  id: string,
  text: string,
) {
  return z
    .object({ bot: z.literal(bot), seq: z.number().int().positive() })
    .parse(await post(url + "/send", { bot, route, id, text }));
}

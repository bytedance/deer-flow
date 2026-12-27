import { z } from "zod";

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
  model: z.enum(["default", "fixture", "host"]),
  skills: z.array(z.enum(skillIds)),
  tools: z.array(tool),
});
function avatarsKeys() {
  return Object.keys(avatars) as (keyof typeof avatars)[];
}
const options = z.object({
  model: z.string().nullable(),
  tools: z.array(tool),
});
export type Policy = z.infer<typeof policy>;
export type Options = z.infer<typeof options>;

const registration = z.object({ bot: z.string(), route: z.string() });
const profile = registration.extend({
  display_name: z.string(),
  instructions: z.string(),
  phase: z.string(),
  policy: policy.nullable().default(null),
  deleting: z.boolean().default(false),
});
const turn = z.object({
  seq: z.number(),
  text: z.string(),
  reply: z.string().nullable(),
});

export type Bot = z.infer<typeof profile>;

async function post(
  url: string,
  body: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<unknown> {
  const response = await fetch(url, {
    method: "POST",
    credentials: "omit",
    redirect: "error",
    referrerPolicy: "no-referrer",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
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

export async function saveBot(
  url: string,
  displayName: string,
  instructions: string,
  settings: Policy,
  current?: Bot,
) {
  const identity = current ? { bot: current.bot, route: current.route } : {};
  return registration.parse(
    await post(url + (current ? "/update" : "/create"), {
      ...identity,
      display_name: displayName,
      instructions,
      policy: settings,
    }),
  );
}

export async function history(url: string, route: string, signal: AbortSignal) {
  return turn.array().parse(await post(url + "/history", { route }, signal));
}

export async function sendMessage(
  url: string,
  route: string,
  id: string,
  text: string,
) {
  return z
    .object({ bot: z.string(), seq: z.number() })
    .parse(await post(url + "/send", { route, id, text }));
}

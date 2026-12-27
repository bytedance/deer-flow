import { z } from "zod";

const registration = z.object({ bot: z.string(), route: z.string() });
const profile = registration.extend({
  display_name: z.string(),
  instructions: z.string(),
  phase: z.string(),
});
const turn = z.object({
  seq: z.number(),
  text: z.string(),
  reply: z.string().nullable(),
});

export type Bot = z.infer<typeof profile>;

async function post(
  url: string,
  body: Record<string, string>,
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

export async function createBot(
  url: string,
  displayName: string,
  instructions: string,
) {
  return registration.parse(
    await post(url + "/create", { display_name: displayName, instructions }),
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

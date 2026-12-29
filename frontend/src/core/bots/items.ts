import { z } from "zod";

import { type Bot, BotDeskError, requestDesk } from "./api";

export const TITLE_LIMIT = 200;
export const PROMPT_LIMIT = 500;
const REQUEST_TIMEOUT = 60_000;

const itemState = z.enum([
  "planned",
  "in_progress",
  "waiting",
  "needs_you",
  "done",
  "canceled",
]);
export type ItemState = z.infer<typeof itemState>;
export type ItemMove = Exclude<ItemState, "planned">;

export const ITEM_MOVES: Record<ItemState, readonly ItemMove[]> = {
  planned: ["in_progress", "waiting", "needs_you", "canceled"],
  in_progress: ["done", "waiting", "needs_you", "canceled"],
  waiting: ["in_progress", "needs_you", "canceled"],
  needs_you: ["in_progress", "waiting", "canceled"],
  done: [],
  canceled: [],
};

const item = z.object({
  id: z.string().min(1),
  title: z.string(),
  state: itemState,
  prompt: z.string().nullable(),
  revision: z.number().int().positive(),
  created_at: z.number(),
  updated_at: z.number(),
});
export type Item = z.infer<typeof item>;

const failure = z.object({
  error: z.enum([
    "invalid",
    "session",
    "owner",
    "refused",
    "unknown_bot",
    "stale_selection",
    "unavailable",
    "no_answer",
  ]),
  outcome: z.enum(["unchanged", "unknown"]),
  message: z.string().optional().catch(undefined),
});
type Failure = z.infer<typeof failure>;

export type ItemScope = { bot: string; route: string; config_version: string };
export type ItemChange =
  | { action: "create"; title: string }
  | { action: "move"; id: string; revision: number; state: ItemMove };
export type ItemRequest = Readonly<
  ItemScope & { key: string; prompt?: string } & ItemChange
>;

export class ItemError extends BotDeskError {
  constructor(
    status: number,
    readonly code: Failure["error"] | null,
    readonly outcome: Failure["outcome"],
    readonly reason?: string,
  ) {
    super(status);
  }
}

export function itemScope({
  bot,
  route,
  config_version,
}: Bot): ItemScope | null {
  return config_version ? { bot, route, config_version } : null;
}

export function isClosed({ state }: Item): boolean {
  return ITEM_MOVES[state].length === 0;
}

export function createRequest(scope: ItemScope, title: string): ItemRequest {
  return Object.freeze({
    ...scope,
    action: "create",
    key: crypto.randomUUID(),
    title,
  });
}

export function moveRequest(
  scope: ItemScope,
  { id, revision }: Item,
  state: ItemMove,
  prompt?: string,
): ItemRequest {
  return Object.freeze({
    ...scope,
    action: "move",
    key: crypto.randomUUID(),
    id,
    revision,
    state,
    ...(state === "needs_you" ? { prompt } : {}),
  });
}

export async function readItemFailure(response: Response): Promise<ItemError> {
  const body = failure.safeParse(await response.json().catch(() => null));
  if (body.success)
    return new ItemError(
      response.status,
      body.data.error,
      body.data.outcome,
      body.data.message,
    );
  return new ItemError(
    response.status,
    null,
    response.status >= 400 && response.status < 500 ? "unchanged" : "unknown",
  );
}

async function requestItems<Answer>(
  url: string,
  body: Record<string, unknown>,
  answer: z.ZodType<Answer>,
  signal: AbortSignal,
): Promise<Answer> {
  try {
    const response = await requestDesk(
      url,
      body,
      AbortSignal.any([signal, AbortSignal.timeout(REQUEST_TIMEOUT)]),
    );
    if (!response.ok) throw await readItemFailure(response);
    return answer.parse(await response.json());
  } catch (error) {
    if (error instanceof ItemError) throw error;
    throw new ItemError(0, null, "unknown");
  }
}

export async function listItems(
  url: string,
  scope: ItemScope,
  signal: AbortSignal,
): Promise<Item[]> {
  const { items } = await requestItems(
    url + "/items",
    scope,
    z.object({ items: item.array() }),
    signal,
  );
  return items;
}

function answers(request: ItemRequest, result: Item): boolean {
  return request.action === "create"
    ? result.title === request.title
    : result.id === request.id &&
        result.state === request.state &&
        result.revision === request.revision + 1;
}

export async function changeItem(
  url: string,
  request: ItemRequest,
  signal: AbortSignal,
): Promise<Item> {
  const result = await requestItems(
    url + "/item",
    request,
    z.object({ item }),
    signal,
  );
  if (!answers(request, result.item)) throw new ItemError(0, null, "unknown");
  return result.item;
}

export function mergeItem(items: Item[], changed: Item): Item[] {
  const known = items.find(({ id }) => id === changed.id);
  if (!known) return [...items, changed];
  if (known.revision >= changed.revision) return items;
  return items.map((entry) => (entry.id === changed.id ? changed : entry));
}

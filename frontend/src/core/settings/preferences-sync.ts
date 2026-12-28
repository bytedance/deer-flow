import { z } from "zod";

import {
  isValidNavKey,
  MAX_NAV_LAYOUT_ENTRIES,
  parseNavLayout,
  type NavLayout,
} from "./nav-layout";

/**
 * The account's sidebar layout, structurally valid for the current version and
 * within the limits the Gateway enforces (50 entries of 1-64 characters per
 * list). A layout outside them is read-only rather than a 422 on write-back.
 * Only shape is checked here: `parseNavLayout` owns the tolerant semantics
 * (deduplication, dropping non-string entries) and must not turn a malformed
 * layout into the default, which a later write-back could save over it.
 */
const navLayoutSchema = z.custom<NavLayout>((value) => {
  if (
    typeof value !== "object" ||
    value === null ||
    Array.isArray(value) ||
    (value as { version?: unknown }).version !== 1
  ) {
    return false;
  }
  const record = value as Record<string, unknown>;
  if (
    !Object.keys(record).every(
      (key) => key === "version" || key === "primary" || key === "more",
    )
  ) {
    return false;
  }
  const { primary, more } = record;
  return [primary, more].every(
    (list) =>
      Array.isArray(list) &&
      list.length <= MAX_NAV_LAYOUT_ENTRIES &&
      list.every((key) => typeof key === "string" && isValidNavKey(key)),
  );
});

const fields = {
  notification_enabled: z.boolean().nullable(),
  model_name: z.string().max(200).nullable(),
  mode: z.enum(["flash", "thinking", "pro", "ultra"]).nullable(),
  // Provider contracts may add values such as `max`; the Gateway validates
  // the token against the selected model (issue #5073).
  reasoning_effort: z
    .string()
    .max(32)
    .regex(/^[A-Za-z0-9_.-]+$/)
    .nullable(),
  // The web UI language. Not a local setting: the Gateway reads it to word
  // scheduled-task IM notices in the language the user reads DeerFlow in.
  locale: z.enum(["en-US", "zh-CN"]).nullable(),
  // The sidebar menu order; null means the account has no saved layout.
  nav_layout: navLayoutSchema.nullable(),
};
const schema = z.object(fields).partial();
export type Preferences = z.infer<typeof schema>;

/** Keep valid individual preferences; never copy arbitrary runtime context. */
export function parsePreferences(value: unknown): Preferences {
  if (!value || typeof value !== "object") return {};
  const valid: Record<string, unknown> = {};
  for (const [key, field] of Object.entries(fields)) {
    const raw = (value as Record<string, unknown>)[key];
    // A future or malformed layout fails the schema and is dropped; only a
    // structurally valid current-version layout gets the tolerant parse.
    const candidate =
      key === "nav_layout" && raw && navLayoutSchema.safeParse(raw).success
        ? parseNavLayout(raw)
        : raw;
    const parsed = field.safeParse(candidate);
    if (parsed.success) valid[key] = parsed.data;
  }
  return schema.parse(valid);
}

interface SyncIO {
  read: () => Promise<Preferences>;
  /**
   * Reconcile the outbox with a just-read server copy. Runs after `confirmed`
   * holds that copy and before it is published, so discards and edits made
   * here apply against fresh data instead of the previous snapshot.
   */
  afterRead?: (value: Preferences) => void;
  /** The pending field a failed patch was rejected for, if the error names one. */
  rejectedField?: (
    error: unknown,
    sent: Preferences,
  ) => keyof Preferences | undefined;
  patch: (value: Preferences) => Promise<void>;
  apply: (value: Preferences) => void;
  savePending: (value: Preferences) => void;
  saveConfirmed?: (value: Preferences, sent?: Preferences) => void;
}

/** One instance belongs to one account and one tab, including its outbox. */
export class PreferencesSync {
  private stopped = false;
  private running?: Promise<void>;

  constructor(
    private readonly io: SyncIO,
    private confirmed: Preferences,
    private pending: Preferences,
  ) {
    this.publish();
  }

  private publish() {
    this.io.apply({ ...this.confirmed, ...this.pending });
  }

  edit(value: Preferences) {
    if (this.stopped) return;
    this.pending = { ...this.pending, ...value };
    this.io.savePending(this.pending);
    this.publish();
  }

  /**
   * Drop a field the server must never receive — an older Gateway rejects
   * unknown fields with 422, which would retry forever and hold every other
   * preference edit in the outbox, including one persisted in sessionStorage
   * by an earlier session against a newer Gateway.
   */
  discardPending(field: keyof Preferences) {
    if (!Object.hasOwn(this.pending, field)) return;
    delete this.pending[field];
    this.io.savePending(this.pending);
    this.publish();
  }

  hasPending(): boolean {
    return Object.keys(this.pending).length > 0;
  }

  getPending(): Preferences {
    return { ...this.pending };
  }

  stop() {
    this.stopped = true;
  }

  flush(): Promise<void> {
    if (this.stopped) return Promise.resolve();
    this.running ??= this.run().finally(() => {
      this.running = undefined;
    });
    return this.running;
  }

  private async run() {
    const remote = await this.io.read();
    if (this.stopped) return;
    this.confirmed = remote;
    this.io.saveConfirmed?.(this.confirmed);
    this.io.afterRead?.(this.confirmed);
    this.publish();
    while (!this.stopped && Object.keys(this.pending).length) {
      const sent = { ...this.pending };
      try {
        await this.io.patch(sent);
      } catch (error) {
        // A stopped session (unmount, sign-out, account switch) must leave the
        // old account's persisted outbox untouched even if a buffered 422
        // arrives after the abort.
        if (this.stopped) return;
        const field = this.io.rejectedField?.(error, sent);
        if (!field || !Object.hasOwn(sent, field)) throw error;
        if (this.stopped) return;
        // The server refuses this field but may accept the rest: drop it so
        // one rejected value cannot hold every other pending edit forever.
        delete this.pending[field];
        this.io.savePending(this.pending);
        this.publish();
        continue;
      }
      if (this.stopped) return;
      this.confirmed = { ...this.confirmed, ...sent };
      this.io.saveConfirmed?.(this.confirmed, sent);
      for (const key of Object.keys(sent) as (keyof Preferences)[]) {
        if (this.pending[key] === sent[key]) delete this.pending[key];
      }
      this.io.savePending(this.pending);
      this.publish();
    }
  }
}

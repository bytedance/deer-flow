import { afterEach, expect, it, rs } from "@rstest/core";

import { getLocalSettings, safeLocalStorage } from "@/core/settings/local";
import {
  getBaseSettingsSnapshot,
  getThreadEffortOverride,
  getThreadModelSnapshot,
  reconcileThreadEffort,
  resolveThreadContext,
  selectThreadModel,
  updateLocalSettings,
  updateThreadSettings,
} from "@/core/settings/store";
import { buildRunContext } from "@/core/threads/hooks";

afterEach(() => {
  rs.restoreAllMocks();
});

it("submits each chat's own effort after another chat edits the account preference", () => {
  const submit = (threadId: string) =>
    buildRunContext({ threadId, settings: getBaseSettingsSnapshot().context });
  updateThreadSettings("chat-a", "context", { reasoning_effort: "high" });
  updateThreadSettings("chat-b", "context", { reasoning_effort: "medium" });
  expect(submit("chat-a")).toMatchObject({
    reasoning_effort: "high",
    mode_default_fields: ["thinking_enabled"],
  });
  expect(submit("chat-b")).toMatchObject({
    reasoning_effort: "medium",
    mode_default_fields: ["thinking_enabled"],
  });
  expect(submit("fresh-chat").mode_default_fields).toContain(
    "reasoning_effort",
  );
  updateThreadSettings("chat-a", "context", {
    mode: "ultra",
    reasoning_effort: "high",
  });
  expect(submit("chat-a").mode_default_fields).toContain("reasoning_effort");
  expect(submit("chat-b").reasoning_effort).toBe("medium");
});

const agentModel = {
  name: "agent",
  display_name: "Agent",
  model: "agent",
  id: "agent",
  supports_reasoning_effort: true,
};

it("keeps effort across chats but resets it on a different model with the same effort options", () => {
  resolveThreadContext("agent-chat", { model_name: "agent" });
  updateThreadSettings("agent-chat", "context", { reasoning_effort: "high" });
  resolveThreadContext("regular-chat", { model_name: "regular" });
  reconcileThreadEffort("agent-chat", agentModel);
  expect(getThreadEffortOverride("agent-chat")).toBe("high");
  expect(getThreadModelSnapshot("agent-chat")).toBeUndefined();

  reconcileThreadEffort("agent-chat", { ...agentModel, name: "replacement" });
  expect(getThreadEffortOverride("agent-chat")).toBeUndefined();
});

it("keeps legacy choices only while the thread model supports them", () => {
  localStorage.setItem("deerflow.thread-reasoning-effort.legacy-chat", "high");
  reconcileThreadEffort("legacy-chat", agentModel);
  expect(getThreadEffortOverride("legacy-chat")).toBe("high");
  reconcileThreadEffort("legacy-chat", {
    ...agentModel,
    supports_reasoning_effort: false,
  });
  expect(getThreadEffortOverride("legacy-chat")).toBeUndefined();
});

it("drops an unsupported effort even when another chat has already resolved the fallback model", () => {
  updateLocalSettings("context", { model_name: "extended" });
  updateThreadSettings("old-chat", "context", { reasoning_effort: "max" });
  updateThreadSettings("other-chat", "context", { reasoning_effort: "medium" });
  resolveThreadContext("other-chat", {
    model_name: "legacy",
    reasoning_effort: "medium",
  });
  // An unrelated save must not promote the automatic fallback to a browser choice.
  updateLocalSettings("notification", { enabled: false });
  expect(getLocalSettings().context.model_name).toBe("extended");
  expect(getThreadModelSnapshot("other-chat")).toBeUndefined();
  const settings = getBaseSettingsSnapshot().context;
  reconcileThreadEffort("old-chat", {
    name: "legacy",
    model: "legacy",
    id: "legacy",
    display_name: "Legacy",
    supports_reasoning_effort: true,
  });
  expect(buildRunContext({ threadId: "old-chat", settings })).toMatchObject({
    model_name: "legacy",
    reasoning_effort: "medium",
    mode_default_fields: ["thinking_enabled", "reasoning_effort"],
  });
});

it("keeps model limits out of browser preferences on unrelated edits", () => {
  const preferred = {
    model_name: "first",
    mode: "ultra",
    reasoning_effort: "high",
  } as const;
  updateLocalSettings("context", preferred);
  resolveThreadContext("agent", {
    model_name: "limited",
    mode: "flash",
    reasoning_effort: undefined,
  });
  updateLocalSettings("notification", { enabled: false });
  expect(getLocalSettings().context).toMatchObject(preferred);
  expect(getBaseSettingsSnapshot().context.mode).toBe("flash");
  // Explicitly picking the already displayed mode must still save it.
  updateThreadSettings("agent", "context", { mode: "flash" });
  expect(getLocalSettings().context.mode).toBe("flash");
});

it("does not claim to save a default when browser storage rejects the write", () => {
  rs.spyOn(safeLocalStorage, "setItem").mockReturnValue(false);
  expect(() => selectThreadModel("blocked-write-thread", "model-B")).toThrow();
  expect(getThreadModelSnapshot("blocked-write-thread")).toBeUndefined();
});

it("persists only the selected conversation without editing account preferences", () => {
  updateLocalSettings("context", { model_name: "parent-A" });
  const before = getBaseSettingsSnapshot();
  selectThreadModel("selection-test-thread", "model-B");
  expect(getThreadModelSnapshot("selection-test-thread")).toBe("model-B");
  expect(getBaseSettingsSnapshot()).toBe(before);
  expect(getThreadModelSnapshot("unrelated-test-thread")).toBeUndefined();
  expect(
    localStorage.getItem("deerflow.thread-model.selection-test-thread"),
  ).toBe("model-B");
});

import { describe, expect, it } from "@rstest/core";

import {
  channelConnectionLabel,
  channelProviderStatus,
  groupChannelConnections,
  providerCanConnect,
  providerCanEditRuntimeConfig,
  providerNeedsRuntimeConfig,
  providerUsesWechatQr,
} from "@/core/channels/provider-state";
import type { ChannelConnection, ChannelProvider } from "@/core/channels/types";

function makeProvider(overrides: Partial<ChannelProvider>): ChannelProvider {
  return {
    provider: "slack",
    display_name: "Slack",
    enabled: true,
    configured: true,
    connectable: true,
    auth_mode: "binding_code",
    connection_status: "not_connected",
    credential_fields: [
      {
        name: "bot_token",
        label: "Bot token",
        type: "password",
        required: true,
      },
    ],
    ...overrides,
  };
}

it("scopes QR setup to WeChat and supports older Gateways", () => {
  expect(providerUsesWechatQr(makeProvider({ provider: "wechat" }))).toBe(true);
  expect(
    providerUsesWechatQr(
      makeProvider({ provider: "wechat", setup_mode: "wechat_qr" }),
    ),
  ).toBe(true);
  expect(
    providerUsesWechatQr(
      makeProvider({ provider: "wechat", setup_mode: "credentials" }),
    ),
  ).toBe(false);
  expect(
    providerUsesWechatQr(
      makeProvider({ provider: "text-test", setup_mode: "wechat_qr" }),
    ),
  ).toBe(false);
  expect(providerUsesWechatQr(makeProvider({ provider: "text-test" }))).toBe(
    false,
  );
});

describe("providerCanConnect", () => {
  it("allows connecting a configured, not yet connected provider", () => {
    expect(providerCanConnect(makeProvider({}))).toBe(true);
  });

  it("does not infer support for additional bindings on older servers", () => {
    expect(
      providerCanConnect(makeProvider({ connection_status: "connected" })),
    ).toBe(false);
    expect(providerCanConnect(makeProvider({}), "connected")).toBe(false);
  });

  it("allows another personal binding when an account is already connected", () => {
    expect(
      providerCanConnect(
        makeProvider({
          personal_binding_enabled: true,
          connection_status: "connected",
        }),
        "connected",
      ),
    ).toBe(true);
  });

  it("does not offer personal binding on a loginless server or offline bot", () => {
    expect(
      providerCanConnect(makeProvider({ personal_binding_enabled: false })),
    ).toBe(false);
    expect(
      providerCanConnect(
        makeProvider({
          personal_binding_enabled: true,
          connectable: undefined,
          unavailable_reason: "Offline",
        }),
      ),
    ).toBe(false);
  });

  it("lets a ready loginless bot restore a revoked notification binding", () => {
    const bot = makeProvider({
      personal_binding_enabled: false,
      proactive_notifications: true,
      connection_status: "connected",
    });
    expect(providerCanConnect(bot, "revoked")).toBe(true);
    expect(providerCanConnect(bot)).toBe(false);
    expect(providerCanConnect(bot, "connected")).toBe(false);
    expect(
      providerCanConnect({ ...bot, proactive_notifications: false }, "revoked"),
    ).toBe(false);
    expect(
      providerCanConnect({ ...bot, unavailable_reason: "Offline" }, "revoked"),
    ).toBe(false);
  });

  it("lets a loginless DingTalk bot bind privately with no prior binding or only a group", () => {
    const bot = makeProvider({
      provider: "dingtalk",
      personal_binding_enabled: false,
      proactive_notifications: true,
      connection_status: "connected",
    });
    expect(providerCanConnect(bot)).toBe(true);
    expect(
      providerCanConnect(
        { ...bot, private_notification_ready: false },
        "connected",
      ),
    ).toBe(true);
    expect(
      providerCanConnect(
        { ...bot, private_notification_ready: true },
        "connected",
      ),
    ).toBe(false);
    expect(providerCanConnect({ ...bot, proactive_notifications: false })).toBe(
      false,
    );
    expect(providerCanConnect({ ...bot, auth_mode: "deep_link" })).toBe(false);
    expect(providerCanConnect({ ...bot, connectable: false })).toBe(false);
  });

  it("rejects a non-connectable provider", () => {
    expect(providerCanConnect(makeProvider({ connectable: false }))).toBe(
      false,
    );
  });

  it("falls back to enabled+configured when connectable is missing", () => {
    expect(providerCanConnect(makeProvider({ connectable: undefined }))).toBe(
      true,
    );
    expect(
      providerCanConnect(
        makeProvider({ connectable: undefined, configured: false }),
      ),
    ).toBe(false);
  });
});

describe("channelProviderStatus", () => {
  it("uses the owner's live rows for personal status even when the catalog summary is stale", () => {
    const provider = makeProvider({
      personal_binding_enabled: true,
      connection_status: "connected",
    });
    expect(channelProviderStatus(provider, false)).toBe("notConnected");
    expect(
      channelProviderStatus(
        { ...provider, connection_status: "revoked" },
        true,
      ),
    ).toBe("connected");
    expect(channelProviderStatus(provider)).toBe("connected");
  });

  it("recognizes an online loginless bot without inventing a personal connection", () => {
    expect(
      channelProviderStatus(
        makeProvider({
          personal_binding_enabled: false,
          connection_status: "connected",
        }),
        false,
      ),
    ).toBe("connected");
  });
});

describe("personal channel connections", () => {
  const connection: ChannelConnection = {
    id: "binding-1",
    provider: "slack",
    status: "connected",
    scopes: [],
    metadata: {},
  };

  it("keeps account and workspace IDs visible when names coincide", () => {
    const named = {
      ...connection,
      external_account_name: "Alex",
      external_account_id: "U1",
      workspace_name: "Engineering",
    };
    expect(channelConnectionLabel({ ...named, workspace_id: "T1" })).toBe(
      "Alex (U1) · Engineering (T1)",
    );
    expect(channelConnectionLabel({ ...named, workspace_id: "T2" })).toBe(
      "Alex (U1) · Engineering (T2)",
    );
  });

  it("falls back on each identity independently, then on the binding ID", () => {
    expect(
      channelConnectionLabel({
        ...connection,
        external_account_name: "Alex",
        workspace_id: "T2",
      }),
    ).toBe("Alex · T2");
    expect(
      channelConnectionLabel({ ...connection, external_account_id: "U1" }),
    ).toBe("U1");
    expect(channelConnectionLabel(connection)).toBe("binding-1");
  });

  it("keeps every active row, including rows whose provider left the enabled catalog", () => {
    const slack = makeProvider({});
    const disabled = makeProvider({ provider: "discord", enabled: false });
    const second = { ...connection, id: "binding-2" };
    const orphan = { ...connection, id: "binding-3", provider: "wechat" };
    expect(
      groupChannelConnections(
        [slack, disabled],
        [
          connection,
          { ...connection, id: "old", status: "revoked" },
          second,
          orphan,
        ],
      ),
    ).toEqual([
      {
        id: "slack",
        provider: slack,
        connections: [connection, second],
        bindingStatus: "connected",
      },
      { id: "wechat", connections: [orphan], bindingStatus: "connected" },
    ]);
  });
});

describe("providerNeedsRuntimeConfig", () => {
  it("requires setup only when enabled and unconfigured with fields", () => {
    expect(
      providerNeedsRuntimeConfig(makeProvider({ configured: false }), true),
    ).toBe(true);
    expect(providerNeedsRuntimeConfig(makeProvider({}), true)).toBe(false);
    expect(
      providerNeedsRuntimeConfig(
        makeProvider({ configured: false, enabled: false }),
        true,
      ),
    ).toBe(false);
    expect(
      providerNeedsRuntimeConfig(
        makeProvider({ configured: false, credential_fields: [] }),
        true,
      ),
    ).toBe(false);
  });

  it("does not prompt regular users to enter server credentials", () => {
    expect(
      providerNeedsRuntimeConfig(makeProvider({ configured: false }), false),
    ).toBe(false);
  });
});

describe("providerCanEditRuntimeConfig", () => {
  it("is editable whenever enabled with credential fields", () => {
    expect(providerCanEditRuntimeConfig(makeProvider({}), true)).toBe(true);
    expect(providerCanEditRuntimeConfig(makeProvider({}), false)).toBe(false);
    expect(
      providerCanEditRuntimeConfig(makeProvider({ enabled: false }), true),
    ).toBe(false);
    expect(
      providerCanEditRuntimeConfig(
        makeProvider({ credential_fields: [] }),
        true,
      ),
    ).toBe(false);
  });
});

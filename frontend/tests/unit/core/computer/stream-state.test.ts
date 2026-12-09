import { describe, expect, it } from "@rstest/core";

import type { ComputerServerMessage } from "@/core/computer/protocol";
import {
  canRequestComputerTakeover,
  canSendComputerInput,
  computerStreamReducer,
  initialComputerStreamState,
  type ComputerStreamAction,
  type ComputerStreamState,
} from "@/core/computer/stream-state";

const NOW = 1_000_000;

function run(
  actions: ComputerStreamAction[],
  from = initialComputerStreamState,
) {
  return actions.reduce(computerStreamReducer, from);
}

function server(message: ComputerServerMessage): ComputerStreamAction {
  return { type: "server", message, now: NOW };
}

const hello = server({
  type: "hello",
  backend: "remote_cua",
  controller: "idle",
  humanInput: true,
  leaseExpiresInSeconds: 60,
  takeoverRequested: true,
  takeoverReason: "Enter the MFA code",
});

function connected(): ComputerStreamState {
  return run([{ type: "connecting" }, { type: "open" }, hello]);
}

function controlling(): ComputerStreamState {
  return run(
    [
      { type: "takeover_sent" },
      server({ type: "control", controller: "human", you: true }),
    ],
    connected(),
  );
}

describe("computerStreamReducer", () => {
  it("records the session facts from hello without granting control", () => {
    const state = connected();
    expect(state).toMatchObject({
      status: "open",
      backend: "remote_cua",
      controller: "idle",
      you: false,
      humanInput: true,
      leaseExpiresAt: NOW + 60_000,
      takeoverRequested: true,
      takeoverReason: "Enter the MFA code",
    });
    expect(canSendComputerInput(state)).toBe(false);
    expect(canRequestComputerTakeover(state)).toBe(true);
  });

  it("allows input only after the server grants this client human control", () => {
    const pending = computerStreamReducer(connected(), {
      type: "takeover_sent",
    });
    expect(pending.takeoverPending).toBe(true);
    expect(canSendComputerInput(pending)).toBe(false);
    expect(canRequestComputerTakeover(pending)).toBe(false);

    const granted = controlling();
    expect(granted).toMatchObject({
      controller: "human",
      you: true,
      takeoverPending: false,
    });
    expect(canSendComputerInput(granted)).toBe(true);
    expect(canRequestComputerTakeover(granted)).toBe(false);
  });

  it("stops input at once on release and returns to idle when confirmed", () => {
    const released = computerStreamReducer(controlling(), {
      type: "release_sent",
    });
    expect(canSendComputerInput(released)).toBe(false);
    const idle = computerStreamReducer(
      released,
      server({ type: "control", controller: "idle", you: false }),
    );
    expect(idle).toMatchObject({ controller: "idle", you: false });
  });

  it("never reports another controller's human state as this client's", () => {
    const state = computerStreamReducer(
      connected(),
      server({ type: "control", controller: "human", you: false }),
    );
    expect(state.you).toBe(false);
    expect(canSendComputerInput(state)).toBe(false);
    expect(canRequestComputerTakeover(state)).toBe(false);
  });

  it("settles a pending takeover with the rejection reason", () => {
    const rejected = run(
      [
        { type: "takeover_sent" },
        server({ type: "input_rejected", reason: "CONTROLLER_BUSY" }),
      ],
      connected(),
    );
    expect(rejected.takeoverPending).toBe(false);
    expect(rejected.rejection).toEqual({
      reason: "CONTROLLER_BUSY",
      sequence: 1,
    });
    const again = computerStreamReducer(
      rejected,
      server({ type: "input_rejected", reason: "CONTROLLER_BUSY" }),
    );
    expect(again.rejection?.sequence).toBe(2);
    expect(
      computerStreamReducer(again, { type: "dismiss_rejection" }).rejection,
    ).toBeNull();
  });

  it("drops control on NOT_CONTROLLER and takeover support on UNSUPPORTED", () => {
    const notController = computerStreamReducer(
      controlling(),
      server({ type: "input_rejected", reason: "NOT_CONTROLLER" }),
    );
    expect(canSendComputerInput(notController)).toBe(false);

    const unsupported = computerStreamReducer(
      connected(),
      server({ type: "input_rejected", reason: "UNSUPPORTED" }),
    );
    expect(unsupported.humanInput).toBe(false);
    expect(canRequestComputerTakeover(unsupported)).toBe(false);
  });

  it("loses control with the connection, as the Gateway drops human to idle", () => {
    const failed = computerStreamReducer(controlling(), {
      type: "failed",
      reason: "connection_failed",
    });
    expect(failed).toMatchObject({
      status: "closed",
      closedReason: "connection_failed",
      controller: null,
      you: false,
    });
    expect(canSendComputerInput(failed)).toBe(false);
    const retry = computerStreamReducer(failed, { type: "connecting" });
    expect(retry.status).toBe("connecting");
    // The failure stays visible until the retry opens.
    expect(retry.closedReason).toBe("connection_failed");
    expect(computerStreamReducer(retry, { type: "open" }).closedReason).toBe(
      null,
    );
  });

  it("tracks edge-triggered takeover notifications", () => {
    const cleared = computerStreamReducer(
      connected(),
      server({ type: "takeover_cleared" }),
    );
    expect(cleared).toMatchObject({
      takeoverRequested: false,
      takeoverReason: null,
    });
    expect(
      computerStreamReducer(
        cleared,
        server({
          type: "takeover_requested",
          reason: "Accept the cookie prompt",
        }),
      ),
    ).toMatchObject({
      takeoverRequested: true,
      takeoverReason: "Accept the cookie prompt",
    });
  });

  it("ends for good on closed and ignores later connection events", () => {
    const ended = computerStreamReducer(
      controlling(),
      server({ type: "closed", reason: "SESSION_ENDED" }),
    );
    expect(ended).toMatchObject({
      status: "ended",
      controller: null,
      you: false,
      leaseExpiresAt: null,
    });
    for (const action of [
      { type: "connecting" },
      { type: "open" },
      { type: "failed", reason: "connection_failed" },
      server({ type: "control", controller: "human", you: true }),
    ] satisfies ComputerStreamAction[]) {
      expect(computerStreamReducer(ended, action)).toBe(ended);
    }
    expect(computerStreamReducer(ended, { type: "reset" })).toBe(
      initialComputerStreamState,
    );
  });

  it("keeps a renderable frame MIME type", () => {
    expect(
      computerStreamReducer(
        connected(),
        server({ type: "frame_format", mime: "image/svg+xml" }),
      ).frameMime,
    ).toBe("image/png");
  });
});

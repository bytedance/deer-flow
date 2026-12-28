import { describe, expect, it } from "@rstest/core";

import {
  buildClickMessage,
  buildKeyMessage,
  buildScrollMessage,
  buildTextMessages,
  COMPUTER_TEXT_MAX_LENGTH,
  parseComputerServerMessage,
  renderableFrameMime,
} from "@/core/computer/protocol";

describe("parseComputerServerMessage", () => {
  it("reads the hello message the Gateway sends first", () => {
    expect(
      parseComputerServerMessage(
        JSON.stringify({
          type: "hello",
          backend: "remote_cua",
          controller: "idle",
          human_input: true,
          lease_expires_in_seconds: 899.6,
          takeover_requested: true,
          takeover_reason: "Log in to the mail client",
        }),
      ),
    ).toEqual({
      type: "hello",
      backend: "remote_cua",
      controller: "idle",
      humanInput: true,
      leaseExpiresInSeconds: 899,
      takeoverRequested: true,
      takeoverReason: "Log in to the mail client",
    });
  });

  it("treats missing or malformed hello fields conservatively", () => {
    expect(
      parseComputerServerMessage(
        JSON.stringify({
          type: "hello",
          controller: "agent",
          human_input: "yes",
          lease_expires_in_seconds: -1,
          takeover_reason: null,
        }),
      ),
    ).toEqual({
      type: "hello",
      backend: null,
      controller: "agent",
      humanInput: false,
      leaseExpiresInSeconds: null,
      takeoverRequested: false,
      takeoverReason: null,
    });
    expect(
      parseComputerServerMessage(
        JSON.stringify({ type: "hello", controller: "root" }),
      ),
    ).toBeNull();
  });

  it("reads control, takeover, rejection, format and closed messages", () => {
    expect(
      parseComputerServerMessage(
        '{"type":"control","controller":"human","you":true}',
      ),
    ).toEqual({ type: "control", controller: "human", you: true });
    expect(
      parseComputerServerMessage(
        '{"type":"takeover_requested","reason":"Solve the CAPTCHA"}',
      ),
    ).toEqual({ type: "takeover_requested", reason: "Solve the CAPTCHA" });
    expect(parseComputerServerMessage('{"type":"takeover_cleared"}')).toEqual({
      type: "takeover_cleared",
    });
    expect(
      parseComputerServerMessage(
        '{"type":"input_rejected","reason":"NOT_CONTROLLER"}',
      ),
    ).toEqual({ type: "input_rejected", reason: "NOT_CONTROLLER" });
    expect(
      parseComputerServerMessage('{"type":"frame_format","mime":"image/png"}'),
    ).toEqual({ type: "frame_format", mime: "image/png" });
    expect(
      parseComputerServerMessage('{"type":"closed","reason":"SESSION_ENDED"}'),
    ).toEqual({ type: "closed", reason: "SESSION_ENDED" });
  });

  it("drops unknown, malformed and non-object messages", () => {
    for (const raw of [
      "not json",
      "[]",
      "null",
      '{"type":"frame"}',
      '{"type":"control","controller":"human"}',
      '{"type":"input_rejected","reason":"TEAPOT"}',
      '{"type":"takeover_requested","reason":"  "}',
    ]) {
      expect(parseComputerServerMessage(raw)).toBeNull();
    }
  });
});

describe("client message builders", () => {
  it("clamps pointer coordinates, counts and amounts to the protocol", () => {
    expect(buildClickMessage({ nx: 1.2, ny: -0.1 }, "right", 7)).toEqual({
      type: "click",
      nx: 1,
      ny: 0,
      button: "right",
      count: 3,
    });
    expect(buildClickMessage({ nx: Number.NaN, ny: 0.5 })).toEqual({
      type: "click",
      nx: 0,
      ny: 0.5,
      button: "left",
      count: 1,
    });
    expect(buildScrollMessage({ nx: 0.5, ny: 0.5 }, "down", 99)).toEqual({
      type: "scroll",
      nx: 0.5,
      ny: 0.5,
      direction: "down",
      amount: 20,
    });
  });

  it("orders unique modifiers and rejects keys the Gateway refuses", () => {
    expect(buildKeyMessage("a", ["shift", "cmd", "shift"])).toEqual({
      type: "key",
      key: "a",
      modifiers: ["cmd", "shift"],
    });
    expect(buildKeyMessage("")).toBeNull();
    expect(buildKeyMessage("x".repeat(33))).toBeNull();
  });

  it("splits long text into protocol-sized chunks without breaking characters", () => {
    expect(buildTextMessages("")).toEqual([]);
    const emoji = "😀";
    const text = "a" + emoji.repeat(COMPUTER_TEXT_MAX_LENGTH);
    const messages = buildTextMessages(text);
    expect(messages.length).toBeGreaterThan(1);
    for (const message of messages) {
      expect(message.type).toBe("text");
      if (message.type !== "text") continue;
      expect(message.text.length).toBeLessThanOrEqual(COMPUTER_TEXT_MAX_LENGTH);
      // No lone surrogate at either end of a chunk.
      expect(/^[\uDC00-\uDFFF]|[\uD800-\uDBFF]$/.test(message.text)).toBe(
        false,
      );
    }
    expect(
      messages
        .map((message) => (message.type === "text" ? message.text : ""))
        .join(""),
    ).toBe(text);
  });

  it("falls back to PNG for frame types the panel does not render", () => {
    expect(renderableFrameMime("image/jpeg; q=0.8")).toBe("image/jpeg");
    expect(renderableFrameMime("text/html")).toBe("image/png");
    expect(renderableFrameMime(undefined)).toBe("image/png");
  });
});

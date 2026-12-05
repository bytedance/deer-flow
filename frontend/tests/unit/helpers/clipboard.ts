import { rs } from "@rstest/core";

/**
 * Emulates an origin that is not a secure context, such as plain HTTP on a LAN
 * address. Browsers do not expose `navigator.clipboard` there, so a copy works
 * only through the `document.execCommand("copy")` fallback in
 * `@/core/clipboard`. Each copy records the text it copied and returns the next
 * of `results` (then `true`). Call `restore()` when the test ends.
 */
export function emulateInsecureClipboard(...results: boolean[]) {
  const copies: string[] = [];
  const saved = {
    clipboard: Object.getOwnPropertyDescriptor(navigator, "clipboard"),
    execCommand: Object.getOwnPropertyDescriptor(document, "execCommand"),
  };
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: undefined,
  });
  Object.defineProperty(document, "execCommand", {
    configurable: true,
    // The fallback appends its selected textarea last, then copies.
    value: rs.fn((command: string) => {
      if (command !== "copy") return false;
      const field = document.body.lastElementChild;
      copies.push(field instanceof HTMLTextAreaElement ? field.value : "");
      return results.shift() ?? true;
    }),
  });
  return {
    copies,
    restore() {
      for (const [target, name, descriptor] of [
        [navigator, "clipboard", saved.clipboard],
        [document, "execCommand", saved.execCommand],
      ] as const) {
        if (descriptor) Object.defineProperty(target, name, descriptor);
        else Reflect.deleteProperty(target, name);
      }
    },
  };
}

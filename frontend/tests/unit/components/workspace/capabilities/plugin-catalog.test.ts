import { describe, expect, test } from "@rstest/core";

import {
  catalogText,
  localizeCatalogBrand,
} from "@/components/workspace/capabilities/plugin-catalog";

describe("capability catalog brand localization", () => {
  test("replaces DeerFlow in English and Chinese catalog copy", () => {
    const text = {
      "en-US": "This capability is supported by DeerFlow.",
      "zh-CN": "DeerFlow 已支持此能力。",
    };
    expect(catalogText(text, "en-US")).toBe(
      "This capability is supported by XIAOE.",
    );
    expect(catalogText(text, "zh-CN")).toBe("小易已支持此能力。");
  });

  test("does not alter technical identifiers or URLs", () => {
    expect(
      localizeCatalogBrand(
        "See https://github.com/bytedance/deer-flow for details.",
        "en-US",
      ),
    ).toBe("See https://github.com/bytedance/deer-flow for details.");
  });
});

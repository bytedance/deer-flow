import { describe, expect, it } from "@rstest/core";

import { loadTranslations } from "@/core/i18n/translations";

function collectStrings(value: unknown): string[] {
  if (typeof value === "string") return [value];
  if (Array.isArray(value)) return value.flatMap(collectStrings);
  if (value && typeof value === "object") {
    return Object.values(value).flatMap(collectStrings);
  }
  return [];
}

describe("core copy loading", () => {
  it("loads only the requested overseas and domestic copy", async () => {
    const [english, chinese] = await Promise.all([
      loadTranslations("en-US"),
      loadTranslations("zh-CN"),
    ]);
    expect(english.inputBox.disclaimer).toBe(
      "XIAOE is AI and can make mistakes",
    );
    expect(chinese.inputBox.disclaimer).toBe(
      "内容由AI生成，重要信息请务必核查",
    );
    expect(english.channels.descriptions.buzz).toBe(
      "Buzz channels and direct messages through your XIAOE agent.",
    );
    expect(chinese.channels.descriptions.buzz).toBe(
      "通过小易智能体接收 Buzz 频道消息和私聊。",
    );
    expect(chinese.knowledge.scope.title).toBe("知识库范围");
  });

  it("uses the localized XIAOE brand copy and welcome descriptions", async () => {
    const [english, chinese] = await Promise.all([
      loadTranslations("en-US"),
      loadTranslations("zh-CN"),
    ]);
    expect(english.pages.appName).toBe("XIAOE");
    expect(chinese.pages.appName).toBe("小易");
    expect(english.workspace.settingsAndMore).toBe("Settings");
    expect(chinese.workspace.settingsAndMore).toBe("设置");
    expect(chinese.welcome.description).toBe(
      "欢迎使用小易，小易可以帮你处理文档，搜索网络、分析数据，更多功能，敬请期待~",
    );
    expect(english.welcome.description).toContain("XIAOE");
    expect(english.welcome.description.endsWith("coming soon~")).toBe(true);
    expect(english.login.tabLogin).toBe("Login");
    expect(english.login.tabRegister).toBe("Register");
    expect(chinese.login.tabLogin).toBe("登录");
    expect(chinese.login.tabRegister).toBe("注册");
    expect(typeof english.login.passwordMinLengthHint).toBe("string");
    expect(typeof chinese.login.showPassword).toBe("string");
  });

  it("does not expose legacy DeerFlow brand copy in locale strings", async () => {
    const [english, chinese] = await Promise.all([
      loadTranslations("en-US"),
      loadTranslations("zh-CN"),
    ]);
    for (const locale of [english, chinese]) {
      const offending = collectStrings(locale).filter((text) =>
        text.includes("DeerFlow"),
      );
      expect(offending).toEqual([]);
    }
  });
});

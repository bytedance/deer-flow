import { describe, expect, it } from "@rstest/core";

import { clientTranslations } from "@/core/i18n/client-translations";
import { getLocaleByLang, normalizeLocale } from "@/core/i18n/locale";
import { loadTranslations } from "@/core/i18n/translations";

describe("core copy loading", () => {
  it("uses Turkish for Turkish browser tags and saved preferences", async () => {
    for (const tag of ["tr", "tr-TR", "TR-tr", "tr-CY"]) {
      expect(normalizeLocale(tag)).toBe("tr-TR");
    }
    expect(normalizeLocale("trial")).toBe("en-US");
    expect(getLocaleByLang("tr")).toBe("tr-TR");
    const turkish = await loadTranslations("tr-TR");
    expect(turkish).toBe(clientTranslations["tr-TR"]);
    expect(turkish.locale.localName).toBe("Türkçe");
    expect(turkish.citations.sourcesSummary(2)).toBe("2 kaynak kullanıldı");
    expect(turkish.workspaceChanges.badge(3, 7, 2)).toBe(
      "3 dosya değişti +7 -2",
    );
  });

  it("loads only the requested overseas and domestic copy", async () => {
    const [english, chinese] = await Promise.all([
      loadTranslations("en-US"),
      loadTranslations("zh-CN"),
    ]);
    expect(english.inputBox.disclaimer).toBe(
      "DeerFlow is AI and can make mistakes",
    );
    expect(chinese.inputBox.disclaimer).toBe(
      "内容由AI生成，重要信息请务必核查",
    );
    expect(english.channels.descriptions.buzz).toBe(
      "Buzz channels and direct messages through your DeerFlow agent.",
    );
    expect(chinese.channels.descriptions.buzz).toBe(
      "通过 DeerFlow 智能体接收 Buzz 频道消息和私聊。",
    );
    expect(chinese.knowledge.scope.title).toBe("知识库范围");
  });
});

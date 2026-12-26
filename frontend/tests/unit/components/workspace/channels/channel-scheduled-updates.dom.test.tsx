import { afterEach, describe, expect, test } from "@rstest/core";
import { cleanup, render, screen } from "@testing-library/react";

import { ChannelScheduledUpdates } from "@/components/workspace/channels/channel-scheduled-updates";
import type { Locale } from "@/core/i18n";
import { I18nContext } from "@/core/i18n/context";
import { enUS } from "@/core/i18n/locales/en-US";
import { zhCN } from "@/core/i18n/locales/zh-CN";

afterEach(cleanup);

function renderIn(
  locale: Locale,
  proactive: boolean | undefined,
  connected?: boolean,
  provider = "wecom",
  restricted?: boolean,
) {
  return render(
    <I18nContext.Provider
      value={{
        locale,
        setLocale: () => undefined,
        t: locale === "zh-CN" ? zhCN : enUS,
      }}
    >
      <ChannelScheduledUpdates
        provider={{
          provider,
          proactive_notifications: proactive,
          private_notification_restricted: restricted,
        }}
        connected={connected}
      />
    </I18nContext.Provider>,
  );
}

describe("ChannelScheduledUpdates", () => {
  for (const [locale, supported, afterConnect, unsupported] of [
    [
      "en-US",
      "Scheduled task updates: supported; manage in Notification settings",
      "Scheduled task updates: supported; connect to manage notifications",
      "Scheduled task updates: not available for this app yet",
    ],
    [
      "zh-CN",
      "定时任务通知：已支持，可在通知设置中管理",
      "定时任务通知：已支持，连接后可管理通知",
      "定时任务通知：此应用暂不支持",
    ],
  ] as const) {
    test.each(["wecom", "dingtalk"])(
      `%s with push that is not connected yet does not claim "sent here" (${locale})`,
      (provider) => {
        renderIn(locale, true, false, provider);
        const line = screen.getByTestId("channel-scheduled-updates");
        expect(line.textContent).toBe(afterConnect);
        expect(line.getAttribute("data-supported")).toBe("true");
      },
    );

    test(`DingTalk explains the private binding before offering notification settings (${locale})`, () => {
      renderIn(locale, true, true, "dingtalk");
      const t = locale === "zh-CN" ? zhCN : enUS;
      expect(screen.getByTestId("channel-scheduled-updates").textContent).toBe(
        t.channels.scheduledUpdates.dingtalkPrivateBinding,
      );
    });

    test(`DingTalk says when the administrator restricts the linked account (${locale})`, () => {
      renderIn(locale, true, true, "dingtalk", true);
      const t = locale === "zh-CN" ? zhCN : enUS;
      expect(screen.getByTestId("channel-scheduled-updates").textContent).toBe(
        t.channels.scheduledUpdates.dingtalkRestricted,
      );
    });

    test(`an app without push says so whether or not it is connected (${locale})`, () => {
      renderIn(locale, false, false);
      expect(screen.getByTestId("channel-scheduled-updates").textContent).toBe(
        unsupported,
      );
    });

    test(`an app with proactive push shows capability rather than promising delivery (${locale})`, () => {
      renderIn(locale, true);
      const line = screen.getByTestId("channel-scheduled-updates");
      expect(line.textContent).toBe(supported);
      expect(line.getAttribute("data-supported")).toBe("true");
      expect(line.querySelector("svg")?.getAttribute("aria-hidden")).toBe(
        "true",
      );
    });

    test(`an app without it says so (${locale})`, () => {
      renderIn(locale, false);
      const line = screen.getByTestId("channel-scheduled-updates");
      expect(line.textContent).toBe(unsupported);
      expect(line.getAttribute("data-supported")).toBe("false");
    });
  }

  test("an older backend that does not report the capability shows nothing", () => {
    renderIn("en-US", undefined);
    expect(screen.queryByTestId("channel-scheduled-updates")).toBeNull();
  });
});

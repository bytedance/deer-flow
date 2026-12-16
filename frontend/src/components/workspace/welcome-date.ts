const ZH_WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"] as const;

/**
 * Formats the current date for the welcome header.
 * zh-CN uses the fixed "YYYY年M月D日 星期X" format; other locales use
 * Intl.DateTimeFormat with a long localized date.
 */
export function formatWelcomeDate(date: Date, locale: string) {
  if (locale === "zh-CN") {
    return `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日 星期${ZH_WEEKDAYS[date.getDay()]}`;
  }
  const options: Intl.DateTimeFormatOptions = {
    year: "numeric",
    month: "long",
    day: "numeric",
    weekday: "long",
  };
  try {
    return new Intl.DateTimeFormat(locale, options).format(date);
  } catch {
    return new Intl.DateTimeFormat("en-US", options).format(date);
  }
}

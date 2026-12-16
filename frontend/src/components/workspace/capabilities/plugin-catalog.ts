import type { LocalizedText, PluginManifest } from "@/core/capabilities/types";
import type { MCPServerConfig } from "@/core/mcp/types";
export type { PluginCategory } from "@/core/capabilities/types";
export type CatalogPlugin = PluginManifest;
export const pluginCategories = [
  "office",
  "knowledge",
  "research",
  "business",
  "development",
  "custom",
] as const;
/**
 * Catalog manifests are synced from the backend, so brand copy is localized at
 * the display layer instead of mutating the synced data.
 */
export function localizeCatalogBrand(text: string, locale: string) {
  if (locale === "zh-CN") {
    return text.replace(/\s*DeerFlow\s*/g, "小易");
  }
  return text.replace(/\bDeerFlow\b/g, "XIAOE");
}
export function catalogText(text: LocalizedText, locale: string) {
  const value = text[locale] ?? text["en-US"] ?? Object.values(text)[0] ?? "";
  return localizeCatalogBrand(value, locale);
}
/** Identity is explicit metadata. A display name never claims an official provider. */
export function catalogForServer(
  config?: MCPServerConfig,
  catalog: PluginManifest[] = [],
) {
  const metadata = config?.capability;
  if (metadata && typeof metadata === "object" && "plugin_id" in metadata) {
    return catalog.find((item) => item.id === metadata.plugin_id);
  }
  return undefined;
}

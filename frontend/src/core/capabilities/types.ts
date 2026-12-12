export type LocalizedText = Record<string, string>;
export type PluginCategory =
  | "office"
  | "knowledge"
  | "research"
  | "business"
  | "development"
  | "custom";
export interface PluginManifest {
  schema_version: 1;
  id: string;
  version: string;
  name: LocalizedText;
  description: LocalizedText;
  setup: LocalizedText;
  category: PluginCategory;
  kind: "mcp" | "cli" | "native";
  adapter: string;
  source: string;
  icon: string | null;
  aliases: string[];
  auth_methods: string[];
  contributions: ("tools" | "skills")[];
  config_schema: {
    type: string;
    properties?: Record<
      string,
      { type: string; title?: string; format?: string }
    >;
    required?: string[];
  };
}
export interface ComputerUseBlockerStatus {
  code: string;
  message: string;
}
/** Projection of the Gateway's Computer Use setup status for the Capability Center panel. */
export interface ComputerUseInstallationStatus {
  backend: string | null;
  ready: boolean;
  blockers: ComputerUseBlockerStatus[];
  pinned_driver_version: string;
  /** Follows the Capability Center install guards, not the agent's computer_install gate. */
  host_install_available: boolean;
  host_install_refusal: string | null;
  /** The listing never probes native permissions; null means "not checked". */
  permissions: Record<string, boolean | null>;
}
export interface CapabilityInstallation {
  id: string;
  plugin_id: string | null;
  adapter: string;
  name: string;
  description: string;
  reference: string;
  selectable?: boolean;
  installed: boolean;
  enabled: boolean | null;
  version: string | null;
  scope: string;
  auth_status: string;
  health: string;
  category: string | null;
  icon: string | null;
  /** Present only on the computer_use adapter's item. */
  computer_use?: ComputerUseInstallationStatus | null;
}
export interface InstallationList {
  items: CapabilityInstallation[];
  can_manage: boolean;
}

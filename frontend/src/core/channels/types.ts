export type ChannelProviderId = "telegram" | "slack" | "discord" | string;

export interface ChannelCredentialField {
  name: string;
  label: string;
  type: string;
  required: boolean;
}

export type ChannelRuntimeConfigValues = Record<string, string>;

export interface ChannelProvider {
  provider: ChannelProviderId;
  display_name: string;
  enabled: boolean;
  configured: boolean;
  connectable?: boolean;
  /** Auth-disabled local runtimes receive messages without personal binding. */
  personal_binding_enabled?: boolean;
  unavailable_reason?: string | null;
  auth_mode: string;
  setup_mode?: "credentials" | "wechat_qr";
  connection_status: string;
  credential_fields: ChannelCredentialField[];
  credential_values?: ChannelRuntimeConfigValues;
  /**
   * The app can receive scheduled-task updates through proactive push. This
   * is a capability, not a notification preference. Older backends may omit it.
   */
  proactive_notifications?: boolean;
  proactive_group_notifications?: boolean;
  /** A connected bot or group alone does not establish a private DingTalk destination. */
  private_notification_ready?: boolean | null;
  /** A private chat is linked, but the robot's `allowed_users` blocks notices to it. */
  private_notification_restricted?: boolean | null;
}

export interface ChannelProvidersResponse {
  enabled: boolean;
  providers: ChannelProvider[];
}

export interface ChannelConnection {
  id: string;
  provider: ChannelProviderId;
  status: string;
  external_account_id?: string | null;
  external_account_name?: string | null;
  workspace_id?: string | null;
  workspace_name?: string | null;
  scopes: string[];
  metadata: Record<string, unknown>;
}

export interface ChannelConnectionsResponse {
  connections: ChannelConnection[];
}

export interface ChannelConnectResponse {
  provider: ChannelProviderId;
  mode: string;
  url?: string | null;
  code: string;
  /** A non-secret receipt for this code. Older Gateways omit it. */
  attempt_id?: string;
  instruction: string;
  expires_in: number;
}

export interface ChannelConnectStatus {
  connection_id: string | null;
}

export type WechatQRLoginSession = {
  id: string;
  status:
    | "pending"
    | "scanned"
    | "verification_required"
    | "confirmed"
    | "expired"
    | "failed";
  error?:
    | "network"
    | "invalid_response"
    | "verification_rejected"
    | "verification_blocked"
    | "already_bound"
    | null;
  qrcode_content: string;
  expires_in: number;
  provider: ChannelProvider | null;
};

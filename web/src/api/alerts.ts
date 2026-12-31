// Alerts and notification channels (stage 7). Secret channel parameters (bot token, webhook
// URL, header values, signing secret) are write-only: the central never returns them, and the
// browser keeps what the user types only in the form until it is sent.
import { request } from "./client";

export type Severity = "critical" | "high" | "medium" | "low" | "info";
export const SEVERITIES: readonly Severity[] = ["critical", "high", "medium", "low", "info"];

export type AlertEventId =
  | "stack_not_restarted"
  | "integrity_check_failed"
  | "restore_test_failed"
  | "backup_failed"
  | "round_skipped"
  | "second_copy_failed"
  | "stack_skipped_node_unreachable"
  | "node_unreachable"
  | "operation_unknown"
  | "unknown_copy"
  | "catalog_copy_failed"
  | "recovery_hold"
  | "stack_running_on_left_node"
  | "stack_running_on_two_nodes"
  | "restore_data_failed"
  | "copy_incomplete"
  | "destination_almost_full"
  | "certificate_not_renewed"
  | "failed_logins"
  | "agent_outdated"
  | "migration_waiting"
  | "portainer_backup_failed"
  | "portainer_stack_elsewhere"
  | "stack_needs_choice"
  | "stack_scheduled"
  | "round_summary";

export type DeliveryStatus = "pending" | "sent" | "failed" | "cancelled";

export interface AlertDelivery {
  channel_id: string;
  channel_name: string;
  channel_kind: ChannelKind;
  kind: "open" | "resolved";
  status: DeliveryStatus;
  attempts: number;
  last_error: string | null;
  sent_at: string | null;
  created_at: string;
}

export interface AlertItem {
  id: string;
  event: AlertEventId;
  severity: Severity;
  kind: "lasting" | "one_shot";
  status: "open" | "closed";
  params: Record<string, string | number | boolean | null | string[]>;
  node_id: string | null;
  stack_id: string | null;
  operation_id: string | null;
  occurrences: number;
  created_at: string;
  last_seen_at: string;
  closed_at: string | null;
  /** `system`: the problem ended; `gone`: its subject is gone or no longer monitored; `user`:
   * an administrator closed it. */
  closed_by: "system" | "gone" | "user" | null;
  unread: boolean;
  delivery_failed: boolean;
}

export interface AlertDetail extends AlertItem {
  deliveries: AlertDelivery[];
}

export interface AlertPage {
  items: AlertItem[];
  has_more: boolean;
}

export interface AlertSummary {
  unread: number;
  open: number;
  open_by_severity: Partial<Record<Severity, number>>;
}

export interface AlertEvent {
  id: AlertEventId;
  severity: Severity;
  kind: "lasting" | "one_shot";
}

export type ChannelKind = "telegram" | "webhook" | "email";
export type WebhookMethod = "POST" | "PUT" | "PATCH" | "GET";
export type BodyFormat = "json" | "form" | "text";

export interface TelegramSummary {
  chat_id: string;
  api_url: string;
  token_set: boolean;
}

export interface WebhookSummary {
  url_hint: string;
  method: WebhookMethod;
  headers: string[];
  body_format: BodyFormat;
  body_template: string;
  hmac_set: boolean;
}

export type MailSecurity = "starttls" | "tls" | "none";
export const MAIL_PORTS: Record<MailSecurity, number> = { starttls: 587, tls: 465, none: 25 };

export interface EmailSummary {
  host: string;
  port: number;
  security: MailSecurity;
  username: string | null;
  password_set: boolean;
  sender: string;
  recipients: string[];
}

export interface AlertChannel {
  id: string;
  name: string;
  kind: ChannelKind;
  enabled: boolean;
  language: string;
  min_severity: Severity;
  events: AlertEventId[] | null;
  summary: Partial<TelegramSummary & WebhookSummary & EmailSummary>;
  last_sent_at: string | null;
  last_error: string | null;
  last_error_at: string | null;
  failed_deliveries: number;
  created_at: string;
  updated_at: string;
}

export interface TelegramInput {
  /** Omitted: keep the stored token. */
  token?: string;
  chat_id: string;
  /** Omitted: keep the stored server; null: the public Bot API server. */
  api_url?: string | null;
}

export interface WebhookInput {
  /** Omitted: keep the stored URL. */
  url?: string;
  method: WebhookMethod;
  /** A header without `value` keeps its stored value. */
  headers: { name: string; value?: string }[];
  body_format: BodyFormat;
  body_template?: string;
  hmac_secret?: string;
  hmac_remove?: boolean;
}

export interface EmailInput {
  host: string;
  port: number;
  security: MailSecurity;
  username: string | null;
  /** Omitted: the stored one is kept. */
  password?: string;
  sender: string;
  recipients: string[];
}

export interface ChannelInput {
  name: string;
  enabled: boolean;
  language: string;
  min_severity: Severity;
  events: AlertEventId[] | null;
  telegram?: TelegramInput;
  webhook?: WebhookInput;
  email?: EmailInput;
}

export interface AlertSettings {
  web_url: string | null;
  retention_days: number;
}

/** Placeholders of the webhook body template (written with double braces). */
export const WEBHOOK_PLACEHOLDERS = [
  "event",
  "severity",
  "state",
  "title",
  "message",
  "node",
  "stack",
  "link",
  "alert_id",
  "time",
] as const;

export const DEFAULT_BODY_TEMPLATE =
  '{"event": "{{event}}", "severity": "{{severity}}", "state": "{{state}}", ' +
  '"title": "{{title}}", "message": "{{message}}", "link": "{{link}}"}';

const id = (value: string) => encodeURIComponent(value);

export const alertsApi = {
  list: (state: "open" | "closed", opts: { before?: string; limit?: number; background?: boolean } = {}) =>
    request<AlertPage>("GET", "/alerts", {
      query: { state, before: opts.before, limit: opts.limit },
      background: opts.background,
    }),
  /** Unread count for the menu badge; polled in the background. */
  summary: (opts: { background?: boolean } = {}) =>
    request<AlertSummary>("GET", "/alerts/summary", { background: opts.background }),
  get: (alertId: string) => request<AlertDetail>("GET", `/alerts/${id(alertId)}`),
  markRead: (alertId: string) => request<AlertDetail>("POST", `/alerts/${id(alertId)}/read`),
  markAllRead: () => request<AlertSummary>("POST", "/alerts/read-all"),
  close: (alertId: string) => request<AlertDetail>("POST", `/alerts/${id(alertId)}/close`),
  events: () => request<AlertEvent[]>("GET", "/alerts/events"),
  settings: () => request<AlertSettings>("GET", "/alerts/settings"),
  saveSettings: (patch: Partial<AlertSettings>) => request<AlertSettings>("PATCH", "/alerts/settings", { body: patch }),
};

export const channelsApi = {
  list: () => request<AlertChannel[]>("GET", "/alerts/channels"),
  create: (kind: ChannelKind, input: ChannelInput) =>
    request<AlertChannel>("POST", "/alerts/channels", { body: { kind, ...input } }),
  update: (channelId: string, patch: Partial<ChannelInput>) =>
    request<AlertChannel>("PATCH", `/alerts/channels/${id(channelId)}`, { body: patch }),
  remove: (channelId: string) => request<void>("DELETE", `/alerts/channels/${id(channelId)}`),
  test: (channelId: string) =>
    request<{ ok: boolean; error: string | null }>("POST", `/alerts/channels/${id(channelId)}/test`),
};

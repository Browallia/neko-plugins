import type { HostBridge } from "./workbench-bridge";

export type Quote = {
  reply_to?: number | null;
  quoted_role?: "user" | "assistant" | null;
  quoted_text?: string | null;
};

export type SubscribeEvents = HostBridge["events"]["subscribe"];

export type DecisionOption = {
  id: string;
  label: string;
  description?: string;
  recommended?: boolean;
};

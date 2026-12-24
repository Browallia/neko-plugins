export type Quote = {
  reply_to?: number | null;
  quoted_role?: "user" | "assistant" | null;
  quoted_text?: string | null;
};

export type PluginEventFrame = {
  type: "plugin_event";
  id?: string;
  plugin_id: string;
  event: string;
  droppable?: boolean;
  payload: Record<string, unknown>;
};

export type HostEvent =
  | { type: "sync" }
  | PluginEventFrame
  | { type: string; [key: string]: unknown };

export type SubscribeEvents = (listener: (event: HostEvent) => void) => () => void;

export type DecisionOption = {
  id: string;
  label: string;
  description?: string;
  recommended?: boolean;
};

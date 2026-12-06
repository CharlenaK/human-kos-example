/**
 * MCP Apps guest handshake for the host-managed iframe.
 *
 * When Open WebUI renders `ui://kos-engine/map` it mounts the map HTML inside a
 * sandboxed `srcdoc` iframe and waits for the app to speak MCP Apps (SEP-1865) over
 * `postMessage`. `MCPApp.svelte` starts a 30 s timer at mount and prints
 * "App did not initialize" if no `ui/initialize` arrives, then tears the bridge down.
 * The map rendered and fetched data regardless, so the symptom was a bare status line
 * above a perfectly working map (BUG-01) — the app simply never answered.
 *
 * The exchange, as implemented by `@modelcontextprotocol/ext-apps` `AppBridge`:
 *
 *   guest -> host  {jsonrpc, id, method: "ui/initialize", params: {appInfo,
 *                   appCapabilities, protocolVersion}}
 *   host  -> guest {jsonrpc, id, result: {protocolVersion, hostInfo,
 *                   hostCapabilities, hostContext}}
 *   guest -> host  {jsonrpc, method: "ui/notifications/initialized", params: {}}
 *   host  -> guest {jsonrpc, method: "ui/notifications/tool-input" | "tool-result" ...}
 *   host  -> guest {jsonrpc, id, method: "ui/resource-teardown"} -> result {}
 *
 * Host messages arrive from `window.parent`; ours must be sent to it. Standalone use
 * (`/map` in a browser tab) has no host at all, so `connectMcpHost()` returns null and
 * nothing in the page changes.
 */

/** Protocol version the Open WebUI bridge negotiates (`LATEST_PROTOCOL_VERSION`). */
const PROTOCOL_VERSION = "2026-01-26";

/** The host gives up after 30 s; answer well before that so the message never appears. */
const INITIALIZE_TIMEOUT_MS = 10_000;

const REQUEST_TEARDOWN = "ui/resource-teardown";
const HOST_CONTEXT_CHANGED = "ui/notifications/host-context-changed";
const TOOL_INPUT = "ui/notifications/tool-input";
const TOOL_RESULT = "ui/notifications/tool-result";
const REQUEST_TEARDOWN_NOTIFICATION = "ui/notifications/request-teardown";

type JsonRpcId = number | string;

interface JsonRpcBase {
  jsonrpc: "2.0";
}

interface JsonRpcRequest extends JsonRpcBase {
  id: JsonRpcId;
  method: string;
  params?: Record<string, unknown>;
}

interface JsonRpcNotification extends JsonRpcBase {
  method: string;
  params?: Record<string, unknown>;
}

interface JsonRpcResponse extends JsonRpcBase {
  id: JsonRpcId | null;
  result?: unknown;
  error?: { code: number; message: string };
}

type IncomingMessage = JsonRpcRequest | JsonRpcNotification | JsonRpcResponse;

export interface McpHostContext {
  theme?: "light" | "dark";
  displayMode?: string;
  [key: string]: unknown;
}

export interface McpHostBridgeOptions {
  appName?: string;
  appVersion?: string;
  /** ARIA/theme context the host reports on initialize and on every change. */
  onHostContext?: (context: McpHostContext) => void;
  /** Arguments of the tool call that opened this app (`kos_open_map`). */
  onToolInput?: (args: Record<string, unknown>) => void;
  /** The tool result the host is rendering this app for. */
  onToolResult?: (result: unknown) => void;
  /** The host is removing this app; release anything long-lived here. */
  onTeardown?: () => void;
}

export interface McpHostBridge {
  /** True once `ui/initialize` was answered and `initialized` was sent. */
  readonly connected: boolean;
  readonly ready: Promise<boolean>;
  /** Fire-and-forget notification (e.g. `ui/notifications/size-changed`). */
  notify(method: string, params?: Record<string, unknown>): void;
  /** JSON-RPC request to the host (`ui/open-link`, `ui/message`, ...). */
  request(method: string, params?: Record<string, unknown>): Promise<unknown>;
  dispose(): void;
}

function isResponse(message: IncomingMessage): message is JsonRpcResponse {
  return "id" in message && ("result" in message || "error" in message);
}

/** True when this page is running inside a host frame rather than a browser tab. */
export function isHostedFrame(): boolean {
  return typeof window !== "undefined" && window.parent !== window;
}

export function connectMcpHost(options: McpHostBridgeOptions = {}): McpHostBridge | null {
  if (!isHostedFrame()) return null;

  const parentWindow = window.parent;
  const pending = new Map<JsonRpcId, { resolve: (value: unknown) => void; reject: (error: Error) => void; timer: number }>();
  let nextId = 1;
  let connected = false;
  let disposed = false;

  const post = (message: JsonRpcBase & Record<string, unknown>): void => {
    if (disposed) return;
    parentWindow.postMessage(message, "*");
  };

  const notify = (method: string, params?: Record<string, unknown>): void => {
    if (!connected) return;
    post({ jsonrpc: "2.0", method, params: params ?? {} });
  };

  const request = (method: string, params?: Record<string, unknown>, timeoutMs = 30_000): Promise<unknown> => {
    if (disposed) return Promise.reject(new Error("MCP host bridge disposed"));
    const id = nextId++;
    return new Promise<unknown>((resolve, reject) => {
      const timer = window.setTimeout(() => {
        pending.delete(id);
        reject(new Error(`MCP host request timed out: ${method}`));
      }, timeoutMs);
      pending.set(id, { resolve, reject, timer });
      post({ jsonrpc: "2.0", id, method, params: params ?? {} });
    });
  };

  const settle = (message: JsonRpcResponse): void => {
    const entry = message.id === null ? undefined : pending.get(message.id);
    if (!entry) return;
    pending.delete(message.id as JsonRpcId);
    window.clearTimeout(entry.timer);
    if (message.error) entry.reject(new Error(message.error.message));
    else entry.resolve(message.result);
  };

  const answer = (id: JsonRpcId, result: unknown): void => {
    post({ jsonrpc: "2.0", id, result });
  };

  /**
   * The host sends requests too (teardown, ping). Answering teardown promptly is what
   * lets `stop()` remove the frame without waiting out its 1 s timeout.
   */
  const handleHostRequest = (message: JsonRpcRequest): void => {
    switch (message.method) {
      case REQUEST_TEARDOWN:
        options.onTeardown?.();
        answer(message.id, {});
        break;
      case "ping":
        answer(message.id, {});
        break;
      default:
        post({
          jsonrpc: "2.0",
          id: message.id,
          error: { code: -32601, message: `Method not found: ${message.method}` },
        });
    }
  };

  const handleNotification = (message: JsonRpcNotification): void => {
    switch (message.method) {
      case HOST_CONTEXT_CHANGED:
        options.onHostContext?.((message.params ?? {}) as McpHostContext);
        break;
      case TOOL_INPUT: {
        const args = (message.params as { arguments?: Record<string, unknown> } | undefined)?.arguments;
        options.onToolInput?.(args ?? {});
        break;
      }
      case TOOL_RESULT:
        options.onToolResult?.(message.params ?? {});
        break;
      case REQUEST_TEARDOWN_NOTIFICATION:
        options.onTeardown?.();
        break;
      default:
        // Unknown notifications are forward-compatible by design: ignore, never throw.
        break;
    }
  };

  const onMessage = (event: MessageEvent): void => {
    if (event.source !== parentWindow) return;
    const data = event.data as IncomingMessage | undefined;
    if (!data || typeof data !== "object" || data.jsonrpc !== "2.0") return;
    if (isResponse(data)) {
      settle(data);
      return;
    }
    if (typeof data.method !== "string") return;
    if ("id" in data) handleHostRequest(data as JsonRpcRequest);
    else handleNotification(data as JsonRpcNotification);
  };

  const dispose = (): void => {
    if (disposed) return;
    disposed = true;
    connected = false;
    window.removeEventListener("message", onMessage);
    for (const entry of pending.values()) {
      window.clearTimeout(entry.timer);
      entry.reject(new Error("MCP host bridge disposed"));
    }
    pending.clear();
  };

  window.addEventListener("message", onMessage);

  const ready = (async (): Promise<boolean> => {
    try {
      const result = (await request(
        "ui/initialize",
        {
          appInfo: { name: options.appName ?? "human-kos-map", version: options.appVersion ?? "0.1.0" },
          appCapabilities: { availableDisplayModes: ["inline"] },
          protocolVersion: PROTOCOL_VERSION,
        },
        INITIALIZE_TIMEOUT_MS,
      )) as { hostContext?: McpHostContext } | undefined;

      if (disposed) return false;
      connected = true;
      notify("ui/notifications/initialized", {});
      if (result?.hostContext) options.onHostContext?.(result.hostContext);
      return true;
    } catch {
      // No host answered: this page is embedded in some other frame. Stay silent — the
      // standalone map must keep working exactly as before.
      dispose();
      return false;
    }
  })();

  return {
    get connected() {
      return connected;
    },
    ready,
    notify,
    request,
    dispose,
  };
}

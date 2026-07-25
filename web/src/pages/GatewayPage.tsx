import { Button } from "@nous-research/ui/ui/components/button";
import { Spinner } from "@nous-research/ui/ui/components/spinner";
import { Typography } from "@nous-research/ui/ui/components/typography/index";
import {
  AlertCircle,
  Bot,
  CheckCircle2,
  FileCode2,
  FileText,
  Loader2,
  MessageSquarePlus,
  PanelRight,
  RefreshCw,
  Send,
  User,
  Wrench,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
} from "react";

import { Markdown } from "@/components/Markdown";
import { usePageHeader } from "@/contexts/usePageHeader";
import { useProfileScope } from "@/contexts/useProfileScope";
import { api, type SessionInfo, type SessionMessage } from "@/lib/api";
import {
  GatewayClient,
  type ConnectionState,
  type GatewayEvent,
} from "@/lib/gatewayClient";
import { cn, timeAgo } from "@/lib/utils";

type ChatMessage = {
  id: string;
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  streaming?: boolean;
  status?: string;
};

type Artifact = {
  id: string;
  title: string;
  kind: "file" | "tool" | "media" | "note";
  detail: string;
  body?: string;
};

type ToolEventPayload = {
  tool_id?: string;
  name?: string;
  context?: string;
  summary?: string;
  result?: unknown;
  result_text?: string;
  inline_diff?: string;
  args?: unknown;
  duration_s?: number;
};

type MessagePayload = {
  text?: string;
  status?: string;
};

type SessionCreateResponse = {
  session_id: string;
  stored_session_id?: string;
  messages?: Array<{ role?: string; content?: string | null }>;
};

type SessionResumeResponse = SessionCreateResponse & {
  resumed?: string;
  running?: boolean;
};

const SESSION_LIMIT = 40;
const FILE_RE = /\b(?:[\w.-]+\/)+[\w.@-]+\.[A-Za-z0-9]{1,12}\b/g;
const MEDIA_RE = /\bMEDIA:\s*(.+)$/gim;

function sessionLabel(session: SessionInfo): string {
  return (
    session.title?.trim() ||
    session.preview?.trim() ||
    `Session ${session.id.slice(0, 8)}`
  );
}

function messageFromSession(msg: SessionMessage, index: number): ChatMessage | null {
  if (!msg.content?.trim()) return null;
  return {
    id: `saved-${index}`,
    role: msg.role,
    content: msg.content,
  };
}

function eventSessionId(ev: GatewayEvent): string | null {
  return ev.session_id ?? null;
}

function stringifyResult(value: unknown): string {
  if (typeof value === "string") return value;
  if (value == null) return "";
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function toolArtifact(payload: ToolEventPayload): Artifact {
  const name = payload.name || "tool";
  const id = payload.tool_id || `${name}-${Date.now()}`;
  const summary = payload.summary || payload.context || "Tool completed";
  const body =
    payload.inline_diff ||
    payload.result_text ||
    stringifyResult(payload.result) ||
    stringifyResult(payload.args);
  return {
    id: `tool-${id}`,
    title: name,
    kind: name.includes("file") || body.includes("*** ") ? "file" : "tool",
    detail:
      payload.duration_s != null
        ? `${summary} · ${payload.duration_s.toFixed(1)}s`
        : summary,
    body,
  };
}

function artifactsFromText(text: string): Artifact[] {
  const out: Artifact[] = [];
  const seen = new Set<string>();
  for (const match of text.matchAll(MEDIA_RE)) {
    const path = match[1]?.trim();
    if (!path || seen.has(path)) continue;
    seen.add(path);
    out.push({
      id: `media-${path}`,
      title: path.split("/").pop() || path,
      kind: "media",
      detail: path,
    });
  }
  for (const match of text.matchAll(FILE_RE)) {
    const path = match[0];
    if (seen.has(path)) continue;
    seen.add(path);
    out.push({
      id: `file-${path}`,
      title: path.split("/").pop() || path,
      kind: "file",
      detail: path,
    });
  }
  return out;
}

function mergeArtifacts(current: Artifact[], next: Artifact[]): Artifact[] {
  if (next.length === 0) return current;
  const map = new Map(current.map((a) => [a.id, a]));
  for (const artifact of next) map.set(artifact.id, artifact);
  return Array.from(map.values()).slice(-30);
}

function GatewayStatus({ state }: { state: ConnectionState }) {
  const open = state === "open";
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 rounded border px-2 py-1 text-xs",
        open
          ? "border-success/35 text-success"
          : "border-warning/35 text-warning",
      )}
    >
      <span
        className={cn(
          "h-1.5 w-1.5 rounded-full",
          open ? "bg-success" : "bg-warning",
        )}
      />
      {open ? "Gateway connected" : state}
    </span>
  );
}

function MessageBubble({ message }: { message: ChatMessage }) {
  const isUser = message.role === "user";
  const isAssistant = message.role === "assistant";
  return (
    <div
      className={cn(
        "flex gap-3 px-3 py-3",
        isUser ? "justify-end" : "justify-start",
      )}
    >
      {!isUser && (
        <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded border border-border bg-secondary/40 text-text-secondary">
          {isAssistant ? <Bot className="h-4 w-4" /> : <Wrench className="h-4 w-4" />}
        </div>
      )}
      <div
        className={cn(
          "max-w-[min(48rem,100%)] rounded border px-3 py-2.5",
          isUser
            ? "border-primary/30 bg-primary/10 text-foreground"
            : "border-border bg-card/70 text-foreground",
        )}
      >
        <Markdown content={message.content} streaming={message.streaming} />
        {message.status && message.status !== "complete" && (
          <div className="mt-2 text-xs text-text-tertiary">{message.status}</div>
        )}
      </div>
      {isUser && (
        <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded border border-primary/30 bg-primary/10 text-primary">
          <User className="h-4 w-4" />
        </div>
      )}
    </div>
  );
}

function ArtifactIcon({ kind }: { kind: Artifact["kind"] }) {
  if (kind === "file") return <FileCode2 className="h-4 w-4" />;
  if (kind === "media") return <FileText className="h-4 w-4" />;
  if (kind === "tool") return <Wrench className="h-4 w-4" />;
  return <CheckCircle2 className="h-4 w-4" />;
}

export default function GatewayPage() {
  const { setTitle } = usePageHeader();
  const { profile } = useProfileScope();
  const clientRef = useRef<GatewayClient | null>(null);
  const activeRuntimeSessionRef = useRef<string | null>(null);
  const listReqRef = useRef(0);
  const endRef = useRef<HTMLDivElement | null>(null);

  const [state, setState] = useState<ConnectionState>("idle");
  const [sessions, setSessions] = useState<SessionInfo[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [sessionError, setSessionError] = useState<string | null>(null);
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);
  const [runtimeSessionId, setRuntimeSessionId] = useState<string | null>(null);
  const [storedSessionId, setStoredSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [artifacts, setArtifacts] = useState<Artifact[]>([]);
  const [input, setInput] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setTitle("Gateway");
    return () => setTitle(null);
  }, [setTitle]);

  const loadSessions = useCallback(() => {
    const req = ++listReqRef.current;
    setSessionsLoading(true);
    setSessionError(null);
    api
      .getSessions(SESSION_LIMIT, 0, profile, "recent")
      .then((res) => {
        if (listReqRef.current !== req) return;
        setSessions(res.sessions);
      })
      .catch((e: Error) => {
        if (listReqRef.current !== req) return;
        setSessionError(e.message || "Failed to load sessions");
      })
      .finally(() => {
        if (listReqRef.current === req) setSessionsLoading(false);
      });
  }, [profile]);

  useEffect(() => {
    // Matches existing dashboard data pages: fetch on mount and profile change.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    loadSessions();
  }, [loadSessions]);

  useEffect(() => {
    const client = new GatewayClient();
    clientRef.current = client;
    const offState = client.onState(setState);
    const unsubs = [
      client.on<MessagePayload>("message.delta", (ev) => {
        if (eventSessionId(ev) !== activeRuntimeSessionRef.current) return;
        const text = ev.payload?.text ?? "";
        if (!text) return;
        setMessages((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last?.role === "assistant" && last.streaming) {
            next[next.length - 1] = { ...last, content: last.content + text };
          } else {
            next.push({
              id: `assistant-${Date.now()}`,
              role: "assistant",
              content: text,
              streaming: true,
            });
          }
          return next;
        });
      }),
      client.on<MessagePayload>("message.complete", (ev) => {
        if (eventSessionId(ev) !== activeRuntimeSessionRef.current) return;
        const text = ev.payload?.text ?? "";
        const status = ev.payload?.status;
        setRunning(false);
        setMessages((prev) => {
          const next = [...prev];
          const last = next[next.length - 1];
          if (last?.role === "assistant" && last.streaming) {
            next[next.length - 1] = {
              ...last,
              content: text || last.content,
              streaming: false,
              status,
            };
          } else if (text) {
            next.push({
              id: `assistant-${Date.now()}`,
              role: "assistant",
              content: text,
              status,
            });
          }
          return next;
        });
        setArtifacts((prev) => mergeArtifacts(prev, artifactsFromText(text)));
        loadSessions();
      }),
      client.on<ToolEventPayload>("tool.start", (ev) => {
        if (eventSessionId(ev) !== activeRuntimeSessionRef.current) return;
        const payload = ev.payload ?? {};
        setArtifacts((prev) =>
          mergeArtifacts(prev, [
            {
              id: `running-${payload.tool_id || payload.name || Date.now()}`,
              title: payload.name || "Tool",
              kind: "tool",
              detail: payload.context || "Running",
            },
          ]),
        );
      }),
      client.on<ToolEventPayload>("tool.complete", (ev) => {
        if (eventSessionId(ev) !== activeRuntimeSessionRef.current) return;
        const payload = ev.payload ?? {};
        setArtifacts((prev) =>
          mergeArtifacts(
            prev.filter((a) => a.id !== `running-${payload.tool_id || payload.name}`),
            [toolArtifact(payload)],
          ),
        );
      }),
      client.on<{ message?: string }>("error", (ev) => {
        if (ev.session_id && ev.session_id !== activeRuntimeSessionRef.current) return;
        setRunning(false);
        setError(ev.payload?.message || "Gateway error");
      }),
    ];

    client.connect().catch((e: Error) => setError(e.message));
    return () => {
      for (const off of unsubs) off();
      offState();
      client.close();
      clientRef.current = null;
      activeRuntimeSessionRef.current = null;
    };
  }, [loadSessions]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" });
  }, [messages]);

  const hydrateSelectedSession = useCallback(
    async (id: string) => {
      setError(null);
      setRunning(false);
      setSelectedSessionId(id);
      setStoredSessionId(id);
      setRuntimeSessionId(null);
      activeRuntimeSessionRef.current = null;
      setArtifacts([]);
      const saved = await api.getSessionMessages(id, profile);
      setMessages(
        saved.messages
          .map(messageFromSession)
          .filter((m): m is ChatMessage => Boolean(m)),
      );
      setArtifacts(
        saved.messages.flatMap((m) => artifactsFromText(m.content || "")),
      );
      const client = clientRef.current;
      if (!client || client.state !== "open") return;
      const resumed = await client.request<SessionResumeResponse>("session.resume", {
        cols: 100,
        profile,
        session_id: id,
        source: "web-gateway",
      });
      setRuntimeSessionId(resumed.session_id);
      activeRuntimeSessionRef.current = resumed.session_id;
      setStoredSessionId(resumed.resumed || id);
      setRunning(Boolean(resumed.running));
    },
    [profile],
  );

  const startNewSession = useCallback(async () => {
    setError(null);
    setMessages([]);
    setArtifacts([]);
    setSelectedSessionId(null);
    setStoredSessionId(null);
    setRuntimeSessionId(null);
    activeRuntimeSessionRef.current = null;
    const client = clientRef.current;
    if (!client || client.state !== "open") return;
    const created = await client.request<SessionCreateResponse>("session.create", {
      cols: 100,
      profile,
      source: "web-gateway",
      title: "Gateway chat",
    });
    setRuntimeSessionId(created.session_id);
    activeRuntimeSessionRef.current = created.session_id;
    setStoredSessionId(created.stored_session_id || null);
  }, [profile]);

  useEffect(() => {
    if (state === "open" && !runtimeSessionId && !selectedSessionId) {
      // Bootstraps the initial draft session when the JSON-RPC socket opens.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      startNewSession().catch((e: Error) => setError(e.message));
    }
  }, [runtimeSessionId, selectedSessionId, startNewSession, state]);

  const submit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault();
      const text = input.trim();
      if (!text || running) return;
      const client = clientRef.current;
      if (!client || client.state !== "open") {
        setError("Gateway is not connected");
        return;
      }
      let sid = runtimeSessionId;
      if (!sid) {
        const created = await client.request<SessionCreateResponse>("session.create", {
          cols: 100,
          profile,
          source: "web-gateway",
          title: "Gateway chat",
        });
        sid = created.session_id;
        setRuntimeSessionId(sid);
        activeRuntimeSessionRef.current = sid;
        setStoredSessionId(created.stored_session_id || null);
      }
      setInput("");
      setError(null);
      setRunning(true);
      setMessages((prev) => [
        ...prev,
        { id: `user-${Date.now()}`, role: "user", content: text },
      ]);
      try {
        await client.request("prompt.submit", { session_id: sid, text });
      } catch (e) {
        setRunning(false);
        setError(e instanceof Error ? e.message : String(e));
      }
    },
    [input, profile, runtimeSessionId, running],
  );

  const activeStoredId = storedSessionId || selectedSessionId;
  const emptyState = messages.length === 0;

  const selectedLabel = useMemo(() => {
    const session = sessions.find((s) => s.id === activeStoredId);
    return session ? sessionLabel(session) : "Gateway chat";
  }, [activeStoredId, sessions]);

  return (
    <div className="flex h-full min-h-0 flex-col gap-3 p-3 lg:p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <Typography className="text-lg font-semibold text-foreground">
            {selectedLabel}
          </Typography>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-text-tertiary">
            <GatewayStatus state={state} />
            {profile && <span>Profile: {profile}</span>}
            {activeStoredId && <span>Session: {activeStoredId}</span>}
          </div>
        </div>
        <Button
          outlined
          size="sm"
          onClick={() => startNewSession().catch((e: Error) => setError(e.message))}
          prefix={<MessageSquarePlus />}
        >
          New chat
        </Button>
      </div>

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-3 lg:grid-cols-[18rem_minmax(0,1fr)_21rem]">
        <aside className="hidden min-h-0 overflow-hidden rounded border border-border bg-card/45 lg:flex lg:flex-col">
          <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2">
            <span className="text-display text-xs tracking-wider text-text-tertiary">
              History
            </span>
            <Button
              ghost
              size="icon"
              onClick={loadSessions}
              aria-label="Refresh history"
              title="Refresh history"
            >
              <RefreshCw className={cn(sessionsLoading && "animate-spin")} />
            </Button>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto p-2">
            {sessionError && (
              <div className="mb-2 flex gap-2 rounded border border-destructive/30 p-2 text-xs text-destructive">
                <AlertCircle className="h-4 w-4 shrink-0" />
                <span>{sessionError}</span>
              </div>
            )}
            {sessionsLoading && sessions.length === 0 ? (
              <div className="flex items-center justify-center gap-2 py-8 text-xs text-text-secondary">
                <Spinner /> Loading
              </div>
            ) : (
              <div className="flex flex-col gap-1">
                {sessions.map((session) => {
                  const active = session.id === activeStoredId;
                  return (
                    <button
                      key={session.id}
                      type="button"
                      onClick={() =>
                        hydrateSelectedSession(session.id).catch((e: Error) =>
                          setError(e.message),
                        )
                      }
                      className={cn(
                        "rounded border px-2 py-2 text-left transition",
                        active
                          ? "border-primary/35 bg-primary/10 text-foreground"
                          : "border-transparent text-text-secondary hover:border-border hover:bg-midground/5 hover:text-foreground",
                      )}
                    >
                      <span className="block truncate text-sm font-medium">
                        {sessionLabel(session)}
                      </span>
                      <span className="mt-1 flex items-center gap-1.5 text-[0.6875rem] text-text-tertiary">
                        <span>{timeAgo(session.last_active)}</span>
                        <span aria-hidden>·</span>
                        <span>{session.message_count} msgs</span>
                        {session.source && (
                          <>
                            <span aria-hidden>·</span>
                            <span className="truncate">{session.source}</span>
                          </>
                        )}
                      </span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        </aside>

        <main className="flex min-h-0 flex-col overflow-hidden rounded border border-border bg-card/50">
          <div className="min-h-0 flex-1 overflow-y-auto">
            {emptyState ? (
              <div className="flex h-full min-h-[22rem] items-center justify-center p-6">
                <div className="max-w-md text-center">
                  <div className="mx-auto mb-4 flex h-12 w-12 items-center justify-center rounded border border-border bg-secondary/45 text-text-secondary">
                    <PanelRight className="h-5 w-5" />
                  </div>
                  <Typography className="text-base font-semibold text-foreground">
                    Hermes Gateway
                  </Typography>
                  <p className="mt-2 text-sm text-text-secondary">
                    Start a browser chat with the same Hermes agent behind your
                    Telegram gateway. Generated files and tool output appear on
                    the right as the turn runs.
                  </p>
                </div>
              </div>
            ) : (
              <div className="py-2">
                {messages.map((message) => (
                  <MessageBubble key={message.id} message={message} />
                ))}
                <div ref={endRef} />
              </div>
            )}
          </div>

          {error && (
            <div className="mx-3 mb-2 flex items-start gap-2 rounded border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <form
            onSubmit={submit}
            className="border-t border-border bg-background-base/35 p-3"
          >
            <div className="flex min-h-12 items-end gap-2 rounded border border-input bg-background-base/70 p-2 focus-within:border-primary/45">
              <textarea
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    e.currentTarget.form?.requestSubmit();
                  }
                }}
                placeholder="Message Hermes"
                className="max-h-36 min-h-8 flex-1 resize-none bg-transparent px-1 py-1 text-sm text-foreground outline-none placeholder:text-text-tertiary"
                disabled={state !== "open"}
              />
              <Button
                type="submit"
                size="icon"
                disabled={!input.trim() || running || state !== "open"}
                aria-label="Send message"
                title="Send message"
              >
                {running ? <Loader2 className="animate-spin" /> : <Send />}
              </Button>
            </div>
          </form>
        </main>

        <aside className="min-h-0 overflow-hidden rounded border border-border bg-card/45">
          <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2">
            <span className="text-display text-xs tracking-wider text-text-tertiary">
              Artifacts
            </span>
            <span className="text-xs text-text-tertiary">{artifacts.length}</span>
          </div>
          <div className="min-h-0 h-full overflow-y-auto p-2">
            {artifacts.length === 0 ? (
              <div className="px-2 py-8 text-center text-sm text-text-secondary">
                Generated files, media, and tool results will appear here.
              </div>
            ) : (
              <div className="flex flex-col gap-2 pb-12">
                {artifacts.map((artifact) => (
                  <div
                    key={artifact.id}
                    className="rounded border border-border bg-background-base/35 p-3"
                  >
                    <div className="flex items-start gap-2">
                      <span className="mt-0.5 text-text-secondary">
                        <ArtifactIcon kind={artifact.kind} />
                      </span>
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-sm font-medium text-foreground">
                          {artifact.title}
                        </div>
                        <div className="mt-1 break-words text-xs text-text-tertiary">
                          {artifact.detail}
                        </div>
                      </div>
                    </div>
                    {artifact.body && (
                      <pre className="mt-3 max-h-56 overflow-auto rounded border border-border bg-secondary/35 p-2 text-xs leading-relaxed text-text-secondary">
                        {artifact.body}
                      </pre>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </aside>
      </div>
    </div>
  );
}

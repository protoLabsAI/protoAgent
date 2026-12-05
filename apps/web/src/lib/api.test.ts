import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import {
  ApiError,
  parseErrorBody,
  api,
  apiUrl,
  artifactAppends,
  drainSseBuffer,
  frameIsForeign,
  isColdStart,
  isAgentNotRunning,
  isAgentUnreachable,
  isMemberScoped,
  loadBackgroundReport,
  textFromParts,
  hitlFromParts,
  roomReplyFromParts,
  consumedSteersFromParts,
} from "./api";
import { authRequired, clearAuthRequired } from "./auth";

describe("cold-start detection (ApiError / isColdStart)", () => {
  it("ApiError carries the HTTP status", () => {
    const e = new ApiError(409, "agent 'x' is not running");
    expect(e.status).toBe(409);
    expect(e).toBeInstanceOf(Error);
  });

  it("treats 409 (member spawning) and 502 (booting) as cold-start", () => {
    expect(isColdStart(new ApiError(409, "not running"))).toBe(true);
    expect(isColdStart(new ApiError(502, "not reachable"))).toBe(true);
  });

  it("does NOT treat real HTTP failures (404/500) as cold-start", () => {
    expect(isColdStart(new ApiError(404, "nope"))).toBe(false);
    expect(isColdStart(new ApiError(500, "boom"))).toBe(false);
  });

  it("does NOT retry an agent's own upstream-failure 502 as a cold start (#3973)", () => {
    // `/api/chat` answers a failed model hop with a 502 whose detail carries a `code`;
    // the hub proxy's "agent is not reachable" 502 has a plain-string detail.
    expect(isColdStart(new ApiError(502, "The model provider closed the stream", "server_error"))).toBe(false);
    expect(isColdStart(new ApiError(502, "agent is not reachable"))).toBe(true);
  });

  it("treats a fetch with no HTTP response as cold-start (desktop sidecar booting)", () => {
    // WKWebView throws `TypeError: Load failed` (Chrome: "Failed to fetch") when the
    // local sidecar isn't bound to its port yet on first launch — ride it out rather
    // than flashing "Load failed" in the tasks/notes panels.
    expect(isColdStart(new TypeError("Load failed"))).toBe(true);
    expect(isColdStart(new Error("Failed to fetch"))).toBe(true);
  });
});

describe("a subagent route's model failure is not a cold start (#3991)", () => {
  // `/api/subagents/run|batch` answer a failed model hop with `/api/chat`'s OBJECT detail
  // `{code, message, upstream_status, session_id, error_id}`. With the old plain-string
  // detail the 502 read as the hub proxy's "agent not up yet" and the QueryClient retried
  // it as a cold start, up to 25 times.
  const respond = (status: number, detail: unknown) =>
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: false,
        status,
        statusText: "x",
        text: async () => JSON.stringify({ detail }),
      })),
    );
  const failure = async (call: () => Promise<unknown>) => {
    try {
      await call();
    } catch (e) {
      return e;
    }
    throw new Error("expected the call to reject");
  };
  const detail = (status: number, code: string) => ({
    code,
    message: `The model provider rejected this subagent run (upstream HTTP ${status}).`,
    upstream_status: status,
    session_id: "manual-subagent",
    error_id: "1a2b3c4d",
  });
  afterEach(() => vi.unstubAllGlobals());

  for (const [name, call] of [
    ["runSubagent", () => api.runSubagent({ session_id: "s", type: "researcher", description: "d", prompt: "p" })],
    ["runSubagentBatch", () => api.runSubagentBatch({ session_id: "s", tasks: [{ description: "d", prompt: "p" }] })],
  ] as const) {
    it(`${name}: an upstream 502 is neither a cold start nor an unreachable agent`, async () => {
      respond(502, detail(503, "server_error"));
      const err = await failure(call);
      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).status).toBe(502);
      expect((err as ApiError).code).toBe("server_error");
      expect((err as ApiError).message).toContain("upstream HTTP 503");
      expect(isColdStart(err)).toBe(false);
      expect(isAgentUnreachable(err)).toBe(false);
    });

    it(`${name}: an upstream 429 is not a cold start`, async () => {
      respond(429, detail(429, "rate_limit_error"));
      const err = await failure(call);
      expect((err as ApiError).status).toBe(429);
      expect(isColdStart(err)).toBe(false);
    });
  }

  it("the hub proxy's plain-string 502 still retries as a cold start", async () => {
    respond(502, "agent 'ava' is not reachable");
    const err = await failure(() => api.runSubagent({ session_id: "s", type: "t", description: "d", prompt: "p" }));
    expect(isColdStart(err)).toBe(true);
    expect(isAgentUnreachable(err)).toBe(true);
  });
});

describe("focused-agent-down detection (isAgentNotRunning)", () => {
  it("true ONLY for a 409 (the fleet proxy's 'agent not running')", () => {
    expect(isAgentNotRunning(new ApiError(409, "agent 'x' is not running"))).toBe(true);
    // 502 is a proxy/boot hiccup, not a definitively-down agent — stays a cold-start retry, not recovery.
    expect(isAgentNotRunning(new ApiError(502, "not reachable"))).toBe(false);
    expect(isAgentNotRunning(new ApiError(404, "nope"))).toBe(false);
    expect(isAgentNotRunning(new TypeError("Load failed"))).toBe(false);
    expect(isAgentNotRunning(undefined)).toBe(false);
  });
});

describe("unreachable-remote detection (isAgentUnreachable)", () => {
  it("true ONLY for a 502 (the fleet proxy's 'can't reach the member') — a remote never 409s", () => {
    expect(isAgentUnreachable(new ApiError(502, "agent is not reachable"))).toBe(true);
    expect(isAgentUnreachable(new ApiError(409, "not running"))).toBe(false); // that's a local peer
    expect(isAgentUnreachable(new ApiError(401, "unauthorized"))).toBe(false); // that's a bad token
    expect(isAgentUnreachable(new TypeError("Load failed"))).toBe(false);
    expect(isAgentUnreachable(undefined)).toBe(false);
    // The agent's own upstream-failure 502 (coded detail, #3973) means it IS reachable.
    expect(isAgentUnreachable(new ApiError(502, "provider closed the stream", "server_error"))).toBe(false);
  });
});

describe("isMemberScoped — which 401s belong to a member vs the hub (ADR 0042 §I)", () => {
  const focus = (slug: string | null) =>
    window.history.replaceState({}, "", slug ? `/app/agent/${slug}/` : "/app/");

  it("host window: nothing is member-scoped", () => {
    focus(null);
    expect(isMemberScoped("/api/runtime/status")).toBe(false);
    expect(isMemberScoped("/a2a")).toBe(false);
  });

  it("member window: slug-routed agent paths are member-scoped, hub paths are not", () => {
    focus("ava");
    expect(isMemberScoped("/api/runtime/status")).toBe(true); // proxied to the member
    expect(isMemberScoped("/a2a")).toBe(true);
    expect(isMemberScoped("/api/fleet")).toBe(false); // hub control-plane — stays on the hub
    expect(isMemberScoped("/api/runtime/status", true)).toBe(false); // host:true forces the hub
  });
});

describe("member-scoped 401 must NOT hijack the hub AuthGate (ADR 0042 §I)", () => {
  // The load-bearing behavior: a proxied member's bad/rotated token 401s, but that's the
  // MEMBER's credential problem — tripping the global hub prompt would ask for (and overwrite)
  // the wrong token. request() suppresses notifyAuthRequired() for member-scoped requests.
  const focus = (slug: string | null) =>
    window.history.replaceState({}, "", slug ? `/app/agent/${slug}/` : "/app/");
  const unauthorized = () =>
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: false,
        status: 401,
        statusText: "Unauthorized",
        text: async () => "unauthorized",
      })),
    );

  beforeEach(() => clearAuthRequired());
  afterEach(() => {
    vi.unstubAllGlobals();
    clearAuthRequired();
  });

  it("a HOST-scoped 401 trips the global auth prompt", async () => {
    focus(null);
    unauthorized();
    await expect(api.runtimeStatus()).rejects.toBeInstanceOf(ApiError);
    expect(authRequired()).toBe(true);
  });

  it("a MEMBER-scoped 401 does NOT trip it (it's the member's token, not the hub's)", async () => {
    focus("ava");
    unauthorized();
    await expect(api.runtimeStatus()).rejects.toBeInstanceOf(ApiError);
    expect(authRequired()).toBe(false); // the boot gate / fleet panel own this recovery instead
  });
});

describe("hub-forced fleet settings", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState({}, "", "/app/");
  });

  it("reads and writes the hub even when a member window is focused", async () => {
    window.history.replaceState({}, "", "/app/agent/ava/");
    const calls: { url: string; body?: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({
          url,
          body: init?.body ? JSON.parse(String(init.body)) : undefined,
        });
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, groups: [], messages: [], restart_required: [] }),
          text: async () => "",
        };
      }),
    );

    await api.settingsSchema(true);
    await api.saveSettings({ "fleet.autostart": ["agent-17"] }, "host", true);

    expect(calls.map((c) => c.url)).toEqual(["/api/settings/schema", "/api/settings"]);
    expect(calls[1].body).toEqual({
      updates: { "fleet.autostart": ["agent-17"] },
      layer: "host",
    });
  });
});

describe("member diagnostics API (#3168/#3169)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState({}, "", "/app/");
  });

  it("reads logs through the explicitly selected member, independent of the focused window", async () => {
    window.history.replaceState({}, "", "/app/agent/roxy/");
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(url);
        return {
          ok: true,
          status: 200,
          json: async () => ({ enabled: true, capacity: 2000, returned: 1, lines: ["ava log"] }),
          text: async () => "",
        };
      }),
    );

    await api.memberDiagnosticsLogs("ava", 25);

    expect(calls).toEqual(["/agents/ava/api/diagnostics/logs?lines=25"]);
  });

  it("reads host diagnostics without a proxy prefix and encodes exact task ids", async () => {
    window.history.replaceState({}, "", "/app/agent/ava/");
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push(url);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            task_id: "task/a b",
            context_id: null,
            state: "TASK_STATE_COMPLETED",
            status_message: "",
            last_updated: null,
            history: [],
            artifacts: [],
            accumulated_text: "",
            truncated: [],
            malformed: [],
          }),
          text: async () => "",
        };
      }),
    );

    await api.memberDiagnosticsTask("host", "task/a b");

    expect(calls).toEqual(["/api/diagnostics/tasks/task%2Fa%20b"]);
  });
});

describe("finishSetup carries the archetype's capability contract (ADR 0100)", () => {
  // The wizard's host path is the twin of POST /api/fleet's `requires_tools`: the
  // server records it in the host's archetype-contract.yaml so a wizard-installed archetype
  // gets the contract banner. An empty list is SENT (not omitted) — it clears a
  // stale record from an earlier wizard run.
  const capture = () => {
    const calls: { url: string; body: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({ url, body: JSON.parse(String(init?.body ?? "null")) });
        return { ok: true, status: 200, json: async () => ({ ok: true, message: "ready" }), text: async () => "" };
      }),
    );
    return calls;
  };
  afterEach(() => vi.unstubAllGlobals());

  it("sends requires_tools alongside config + soul", async () => {
    const calls = capture();
    await api.finishSetup({ identity: { name: "pm", operator: "" } } as never, "# PM", ["github_create_issue"]);
    expect(calls[0].url).toMatch(/\/api\/config\/setup$/);
    expect(calls[0].body).toEqual({
      config: { identity: { name: "pm", operator: "" } },
      soul: "# PM",
      requires_tools: ["github_create_issue"],
    });
  });

  it("a contract-free persona sends an EMPTY list, never omits the key", async () => {
    const calls = capture();
    await api.finishSetup({} as never, "# Basic");
    expect((calls[0].body as { requires_tools: unknown }).requires_tools).toEqual([]);
  });
});

const HITL_MIME = "application/vnd.protolabs.hitl-v1+json";

function drain(buffer: string) {
  const frames: unknown[] = [];
  const rest = drainSseBuffer(buffer, (f) => frames.push(f));
  return { frames, rest };
}

describe("drainSseBuffer", () => {
  // The CRLF case is the regression that rendered blank chat bubbles: the a2a-sdk
  // emits `\r\n\r\n` event boundaries, and scanning only for `\n\n` matched zero.
  it("parses a frame on a CRLF boundary", () => {
    const { frames, rest } = drain(`data: {"v":1}\r\n\r\n`);
    expect(frames).toEqual([{ v: 1 }]);
    expect(rest).toBe("");
  });

  it("parses a frame on an LF boundary", () => {
    const { frames } = drain(`data: {"v":2}\n\n`);
    expect(frames).toEqual([{ v: 2 }]);
  });

  it("parses a frame on a CR boundary", () => {
    const { frames } = drain(`data: {"v":3}\r\r`);
    expect(frames).toEqual([{ v: 3 }]);
  });

  it("skips a malformed frame and keeps draining the rest of the buffer", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const { frames, rest } = drain(`data: {"a":1}\n\ndata: {not json\n\ndata: {"b":2}\n\n`);
    expect(frames).toEqual([{ a: 1 }, { b: 2 }]);
    expect(rest).toBe("");
    expect(warn).toHaveBeenCalledOnce();
    warn.mockRestore();
  });

  it("still propagates an error thrown by the frame handler", () => {
    expect(() =>
      drainSseBuffer(`data: {"a":1}\n\n`, () => {
        throw new Error("handler boom");
      }),
    ).toThrow("handler boom");
  });

  it("parses multiple frames from one buffer", () => {
    const { frames } = drain(`data: {"a":1}\r\n\r\ndata: {"b":2}\n\n`);
    expect(frames).toEqual([{ a: 1 }, { b: 2 }]);
  });

  it("leaves an incomplete trailing frame in the returned remainder", () => {
    const { frames, rest } = drain(`data: {"done":1}\n\ndata: {"partial":`);
    expect(frames).toEqual([{ done: 1 }]);
    expect(rest).toBe(`data: {"partial":`);
  });

  it("reassembles a boundary split across two chunks", () => {
    const first = drain(`data: {"split":1}\r`);
    expect(first.frames).toEqual([]); // boundary not yet complete
    const second = drain(first.rest + `\n\r\ndata: {"next":2}\n\n`);
    expect(second.frames).toEqual([{ split: 1 }, { next: 2 }]);
  });

  it("joins multi-line data: payloads and ignores non-data lines", () => {
    const { frames } = drain(`event: message\nid: 7\ndata: {"x":\ndata: 1}\n\n`);
    expect(frames).toEqual([{ x: 1 }]);
  });
});

describe("textFromParts", () => {
  it("concatenates text parts (treating undefined kind as text)", () => {
    expect(
      textFromParts([{ text: "he" }, { kind: "text", text: "llo" }]),
    ).toBe("hello");
  });

  it("skips non-text kinds and empty parts", () => {
    expect(
      textFromParts([{ kind: "data", text: "x" }, { kind: "text", text: "" }, { kind: "text", text: "ok" }]),
    ).toBe("ok");
  });

  it("returns an empty string for undefined parts", () => {
    expect(textFromParts(undefined)).toBe("");
  });
});

describe("artifactAppends — the A2A append flag's wire shape (#1709 companion)", () => {
  // proto3 gives `append` no presence: the SDK OMITS the key at false, so the
  // terminal frame that REPLACES the artifact with the full canonical answer
  // arrives with NO `append` at all. Reading absent as append (`append !== false`,
  // the old mapping) re-appended the whole answer — every streamed turn doubled.
  it("an ABSENT append key is a REPLACE (the terminal last-chunk frame's wire shape)", () => {
    expect(artifactAppends({ artifact: { parts: [{ text: "full answer" }] }, lastChunk: true })).toBe(false);
  });

  it("an explicit append:true is an append (mid-stream chunk frames)", () => {
    expect(artifactAppends({ append: true })).toBe(true);
  });

  it("an explicit append:false is a replace", () => {
    expect(artifactAppends({ append: false })).toBe(false);
  });
});

const ROOM_MIME = "application/vnd.protolabs.room-v1+json";
const STEER_CONSUMED_MIME = "application/vnd.protolabs.steer-consumed-v1+json";

describe("roomReplyFromParts", () => {
  it("carries the author, who addressed them, and their reply", () => {
    const parts = [
      {
        metadata: { mimeType: ROOM_MIME },
        content: { $case: "data", value: { author: "proto", from: "operator", text: "line 40", ok: true } },
      },
    ];
    expect(roomReplyFromParts(parts)).toEqual({
      author: { name: "proto" },
      from: "operator",
      text: "line 40",
      ok: true,
      stopped: undefined,
      addressedTo: undefined,
      inAnswer: false,
      note: false,
    });
  });

  it("carries a delegation ask's summary, background job and error (the delegation row)", () => {
    const got = roomReplyFromParts([
      {
        metadata: { mimeType: ROOM_MIME },
        data: {
          addressed_to: "sonnet",
          text: "the whole brief",
          summary: " Land PR #13 ",
          background: true,
          job_id: "bg-4109c71161eb",
          error: "Error: unknown delegate 'sonet'.",
          ok: false,
        },
      },
    ]);
    expect(got?.addressedTo).toBe("sonnet");
    expect(got?.text).toBe("the whole brief");
    expect(got?.delegation).toEqual({
      summary: "Land PR #13",
      background: true,
      jobId: "bg-4109c71161eb",
      error: "Error: unknown delegate 'sonet'.",
    });
    // An older server's ask carries none of it — the row falls back to the prompt.
    const bare = roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { addressed_to: "proto", text: "x" } }]);
    expect(bare?.delegation).toBeUndefined();
    // A REPLY never carries delegation fields.
    const reply = roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { author: "proto", job_id: "bg-1" } }]);
    expect(reply?.delegation).toBeUndefined();
  });

  it("keeps the frame's wire id, and leaves it off when the frame has none", () => {
    const reply = roomReplyFromParts([
      { metadata: { mimeType: ROOM_MIME }, data: { id: "bg-b67978975314", author: "projectManager", text: "ready" } },
    ]);
    expect(reply?.id).toBe("bg-b67978975314");
    const bare = roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { author: "proto", text: "x" } }]);
    expect(bare && "id" in bare).toBe(false);
  });

  it("reads the server's claim that the turn's answer restates this reply", () => {
    // #3449 — an `@`-addressed turn publishes ONE answer twice: this bubble, and the
    // canonical answer artifact composed from it for consumers that can't render
    // bubbles. `in_answer` is what lets the console render it once.
    const got = roomReplyFromParts([
      { metadata: { mimeType: ROOM_MIME }, data: { author: "protoEngineer", text: "0.17.0", in_answer: true } },
    ]);
    expect(got?.inAnswer).toBe(true);
  });

  it("treats an absent or non-true claim as no claim", () => {
    // A `delegate_to` reply is NOT in the lead's answer (that is the lead's own
    // synthesis), and an older server sends no key at all — both must keep landing the
    // canonical text, or the lead's answer would vanish.
    const delegated = roomReplyFromParts([
      { metadata: { mimeType: ROOM_MIME }, data: { author: "proto", from: "assistant", text: "patched" } },
    ]);
    expect(delegated?.inAnswer).toBe(false);
    const falsey = roomReplyFromParts([
      { metadata: { mimeType: ROOM_MIME }, data: { author: "proto", text: "x", in_answer: "yes" } },
    ]);
    expect(falsey?.inAnswer).toBe(false);
  });

  it("decodes the ROOM's own note — the one shape with neither author nor addressee", () => {
    // #3449: the part of an addressed turn's answer no participant's bubble carries (a
    // clipped catch-up, the round cap, a failed address's line). Its own frame, so the
    // console renders the whole answer exactly once without having to recognise the
    // server's attribution format.
    const got = roomReplyFromParts([
      {
        metadata: { mimeType: ROOM_MIME },
        data: { note: true, from: "room", text: "_Older messages were left out of the catch-up._", ok: true },
      },
    ]);
    expect(got?.note).toBe(true);
    expect(got?.text).toBe("_Older messages were left out of the catch-up._");
    expect(got?.author).toBeUndefined();
    expect(got?.addressedTo).toBeUndefined();
    // It is NOT a claim: a note is what the answer has BEYOND the bubbles, so it can
    // never stand in for the answer.
    expect(got?.inAnswer).toBe(false);
  });

  it("still ignores an author-less, addressee-less frame that is not a note", () => {
    expect(roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { text: "orphan", ok: true } }])).toBeNull();
    expect(
      roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { note: "yes", text: "orphan" } }]),
    ).toBeNull();
  });

  it("reads the flattened proto-JSON form", () => {
    const got = roomReplyFromParts([
      { metadata: { mimeType: ROOM_MIME }, data: { author: "claude-code", from: "proto", text: "patched" } },
    ]);
    expect(got?.author).toEqual({ name: "claude-code" });
    expect(got?.from).toBe("proto");
  });

  it("defaults `from` to the operator when a producer omits it", () => {
    // Pre-#3050 producers send no `from`; the operator is the only addresser then.
    expect(roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { author: "proto" } }])?.from).toBe(
      "operator",
    );
  });

  it("surfaces why a chain stopped", () => {
    const got = roomReplyFromParts([
      { metadata: { mimeType: ROOM_MIME }, data: { author: "proto", stopped: "self_mention" } },
    ]);
    expect(got?.stopped).toBe("self_mention");
  });

  it("leaves an ordinary turn unattributed", () => {
    expect(roomReplyFromParts([{ metadata: { mimeType: "text/plain" }, data: {} }])).toBeNull();
  });

  it("ignores a payload with no author rather than drawing an empty byline", () => {
    expect(roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { ok: false } }])).toBeNull();
    expect(roomReplyFromParts([{ metadata: { mimeType: ROOM_MIME }, data: { author: "" } }])).toBeNull();
  });
});

describe("consumedSteersFromParts", () => {
  it("decodes a FIFO batch and drops malformed rows", () => {
    const parts = [
      {
        metadata: { mimeType: STEER_CONSUMED_MIME },
        content: {
          $case: "data",
          value: { items: [{ id: "s1", text: "first" }, { nope: true }, { id: "s2", text: "second" }] },
        },
      },
    ];
    expect(consumedSteersFromParts(parts)).toEqual([
      { id: "s1", text: "first" },
      { id: "s2", text: "second" },
    ]);
  });

  it("ignores unrelated and empty payloads", () => {
    expect(consumedSteersFromParts([{ metadata: { mimeType: "text/plain" }, data: {} }])).toBeNull();
    expect(
      consumedSteersFromParts([
        {
          metadata: { mimeType: STEER_CONSUMED_MIME },
          content: { $case: "data", value: { items: [] } },
        },
      ]),
    ).toBeNull();
  });
});

describe("hitlFromParts", () => {
  it("reads the A2A 1.0 member-discriminated form (content.$case=data)", () => {
    const parts = [
      { metadata: { mimeType: HITL_MIME }, content: { $case: "data", value: { question: "go?" } } },
    ];
    expect(hitlFromParts(parts)).toEqual({ question: "go?" });
  });

  it("reads the flattened proto-JSON form (top-level data)", () => {
    const parts = [{ metadata: { mimeType: HITL_MIME }, data: { question: "ok?" } }];
    expect(hitlFromParts(parts)).toEqual({ question: "ok?" });
  });

  it("returns null when no part matches the HITL mime", () => {
    expect(hitlFromParts([{ metadata: { mimeType: "text/plain" }, data: {} }])).toBeNull();
  });

  it("returns null for undefined parts", () => {
    expect(hitlFromParts(undefined)).toBeNull();
  });
});

describe("apiUrl — fleet slug routing (ADR 0042)", () => {
  // currentSlug() reads /app/agent/<slug>/ from the URL; drive it via history.
  const focus = (slug: string | null) =>
    window.history.replaceState({}, "", slug ? `/app/agent/${slug}/` : "/app/");

  it("does not slug-prefix on the host window", () => {
    focus(null);
    expect(apiUrl("/plugins/agent_browser/panel")).not.toContain("/agents/");
    expect(apiUrl("/api/runtime/status")).not.toContain("/agents/");
  });

  it("routes a DEFAULT-prefix plugin view (/plugins/<id>/…) to the focused member", () => {
    // The 404 regression: agent_browser/project_board views use the registry's default
    // /plugins/ prefix; without that in isAgentPath, a member's view iframe hit the hub.
    focus("protoPlugins-abf8");
    expect(apiUrl("/plugins/agent_browser/panel")).toContain(
      "/agents/protoPlugins-abf8/plugins/agent_browser/panel",
    );
  });

  it("routes custom-prefix plugin views (/api/plugins/<id>/…) and the agent API", () => {
    focus("m");
    expect(apiUrl("/api/plugins/notes/note")).toContain("/agents/m/api/plugins/notes/note");
    expect(apiUrl("/api/runtime/status")).toContain("/agents/m/api/runtime/status");
  });

  it("routes /media/ (the #1929 media store) to the focused member (#1946)", () => {
    // A media file a member's tool generated lives on the MEMBER — without /media/ in
    // isAgentPath, its console view fetched the hub origin → "Image not available".
    focus("m");
    expect(apiUrl("/media/chart.png?sig=abc")).toBe("/agents/m/media/chart.png?sig=abc");
    focus(null); // host window stays a no-op — same-origin behavior unchanged
    expect(apiUrl("/media/chart.png?sig=abc")).toBe("/media/chart.png?sig=abc");
  });

  it("keeps hub control-plane paths on the hub even in a member window", () => {
    focus("m");
    expect(apiUrl("/api/fleet")).not.toContain("/agents/");
    expect(apiUrl("/api/archetypes")).not.toContain("/agents/");
  });

  it("host:true keeps the SSE token on the hub in a member window (proxied /api/events is validated by the HUB key)", () => {
    // The SSE-token fix: /api/events is proxied and the HUB's auth middleware validates the
    // ?token= with the HUB's key before forwarding, so the token must be hub-signed. Without
    // host:true, /api/sse-token would slug-route and be member-signed → 401 at the hub.
    focus("m");
    expect(apiUrl("/api/sse-token")).toContain("/agents/m/api/sse-token"); // default: slug-routed (the bug)
    expect(apiUrl("/api/sse-token", { host: true })).not.toContain("/agents/"); // the fix
  });
});

describe("frameIsForeign — cross-context stream guard (subagent-stream-isolation #1394 follow-up)", () => {
  // A console turn streams exactly one A2A context (its sessionId); the SDK stamps every frame
  // with its originating contextId, so a frame from a DIFFERENT context is cross-talk to drop.
  // A frame with no contextId is never foreign (back-compat / A2A 0.3 flat shape).
  const SESSION = "sess-1";

  it("drops an artifactUpdate stamped with a different contextId (e.g. a background job)", () => {
    const frame = { result: { artifactUpdate: { taskId: "t9", contextId: "background:bg-7", artifact: { parts: [] } } } };
    expect(frameIsForeign(frame, SESSION)).toBe(true);
  });

  it("keeps an artifactUpdate stamped with this turn's contextId", () => {
    const frame = { result: { artifactUpdate: { taskId: "t1", contextId: SESSION, artifact: { parts: [] } } } };
    expect(frameIsForeign(frame, SESSION)).toBe(false);
  });

  it("keeps an artifactUpdate with NO contextId (older server → guard is a no-op)", () => {
    const frame = { result: { artifactUpdate: { taskId: "t1", artifact: { parts: [] } } } };
    expect(frameIsForeign(frame, SESSION)).toBe(false);
  });

  it("drops foreign statusUpdate and task frames; keeps matching ones", () => {
    expect(frameIsForeign({ result: { statusUpdate: { taskId: "t9", contextId: "other" } } }, SESSION)).toBe(true);
    expect(frameIsForeign({ result: { task: { id: "t9", contextId: "other" } } }, SESSION)).toBe(true);
    expect(frameIsForeign({ result: { statusUpdate: { taskId: "t1", contextId: SESSION } } }, SESSION)).toBe(false);
    expect(frameIsForeign({ result: { task: { id: "t1", contextId: SESSION } } }, SESSION)).toBe(false);
  });

  it("handles the A2A 0.3 flat shape via result.contextId", () => {
    expect(frameIsForeign({ result: { kind: "artifact-update", contextId: "other" } }, SESSION)).toBe(true);
    expect(frameIsForeign({ result: { kind: "artifact-update", contextId: SESSION } }, SESSION)).toBe(false);
  });

  it("never treats an empty / resultless frame as foreign", () => {
    expect(frameIsForeign({}, SESSION)).toBe(false);
    expect(frameIsForeign({ result: {} }, SESSION)).toBe(false);
  });
});

// ── Background report by-id fetch (ADR 0070 D4) ────────────────────────────────
// api.backgroundJob hits GET /api/background/{id} (the only route carrying the FULL
// result); loadBackgroundReport wraps it for the report card / document viewer with
// a legacy list-and-filter fallback that fires ONLY on a 404.

const JOB = "bg-abcdefabcdef";
const GONE = /no longer available/;

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

/** Stub global fetch with a per-URL router; returns the list of requested paths. */
function stubFetch(route: (path: string) => Response) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      calls.push(path);
      return route(path);
    }),
  );
  return calls;
}

describe("api.backgroundJob / loadBackgroundReport (ADR 0070 D4)", () => {
  beforeEach(() => {
    // The apiUrl slug-routing suite above leaves the jsdom URL focused on a member
    // (/app/agent/m/) — reset to the host window so paths aren't /agents/m/-prefixed.
    window.history.replaceState({}, "", "/app/");
  });
  afterEach(() => vi.unstubAllGlobals());

  it("backgroundJob GETs the by-id route and returns the full row", async () => {
    const calls = stubFetch(() =>
      json({ id: JOB, status: "completed", subagent_type: "researcher", description: "dig", result: "the FULL report" }),
    );
    const job = await api.backgroundJob(JOB);
    expect(calls).toEqual([`/api/background/${JOB}`]);
    expect(job.id).toBe(JOB);
    expect(job.result).toBe("the FULL report");
  });

  it("loadBackgroundReport resolves the by-id result without touching the list", async () => {
    const calls = stubFetch(() => json({ id: JOB, status: "completed", result: "full text" }));
    await expect(loadBackgroundReport(JOB)).resolves.toBe("full text");
    expect(calls).toEqual([`/api/background/${JOB}`]);
  });

  it("falls back to list-and-filter ONLY on a 404 (pre-ADR-0070 server)", async () => {
    const calls = stubFetch((path) =>
      path === `/api/background/${JOB}`
        ? json({ detail: "not found" }, 404)
        : json({ enabled: true, jobs: [{ id: JOB, status: "completed", result: "from the list" }] }),
    );
    await expect(loadBackgroundReport(JOB)).resolves.toBe("from the list");
    expect(calls).toEqual([`/api/background/${JOB}`, "/api/background"]);
  });

  it("404 + job absent from the list → the 'no longer available' placeholder", async () => {
    stubFetch((path) =>
      path === `/api/background/${JOB}` ? json({ detail: "gone" }, 404) : json({ enabled: true, jobs: [] }),
    );
    await expect(loadBackgroundReport(JOB)).resolves.toMatch(GONE);
  });

  it("a completed row with an empty result also reads as unavailable", async () => {
    stubFetch(() => json({ id: JOB, status: "completed", result: "" }));
    await expect(loadBackgroundReport(JOB)).resolves.toMatch(GONE);
  });

  it("non-404 failures PROPAGATE (no silent fallback that hides a real error)", async () => {
    const calls = stubFetch(() => json({ detail: "boom" }, 500));
    await expect(loadBackgroundReport(JOB)).rejects.toMatchObject({ status: 500 });
    expect(calls).toEqual([`/api/background/${JOB}`]); // never reached the list
  });
});

// ── SOUL.md version history (#1691) ────────────────────────────────────────────
// The three routes the version-history panel drives: list, fetch-one, restore.
describe("api soul version history (#1691)", () => {
  beforeEach(() => window.history.replaceState({}, "", "/app/")); // host window, no slug prefix
  afterEach(() => vi.unstubAllGlobals());

  it("soulHistory GETs the history list route", async () => {
    const calls = stubFetch(() => json({ versions: [] }));
    await expect(api.soulHistory()).resolves.toEqual({ versions: [] });
    expect(calls).toEqual(["/api/config/soul/history"]);
  });

  it("soulVersion GETs one version and URL-encodes the id", async () => {
    const calls = stubFetch(() => json({ id: "a/b", content: "# persona" }));
    const res = await api.soulVersion("a/b");
    expect(res.content).toBe("# persona");
    expect(calls).toEqual(["/api/config/soul/history/a%2Fb"]); // encodeURIComponent, not a path split
  });

  it("restoreSoulVersion POSTs to the restore route", async () => {
    const seen: { path: string; method?: string }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        seen.push({ path: String(input), method: init?.method });
        return json({ ok: true, messages: ["reloaded"], restored: "20260101T000000.000000Z-abcd1234" });
      }),
    );
    const res = await api.restoreSoulVersion("20260101T000000.000000Z-abcd1234");
    expect(res.ok).toBe(true);
    expect(res.messages).toEqual(["reloaded"]);
    expect(seen[0].path).toBe("/api/config/soul/history/20260101T000000.000000Z-abcd1234/restore");
    expect(seen[0].method).toBe("POST");
  });

  it.each([undefined, "/dev/my app?#&"])("setProjectWrite encodes the optional row path (%s)", async (path) => {
    const seen: { path: string; method?: string; body?: unknown }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        seen.push({ path: String(input), method: init?.method, body: JSON.parse(String(init?.body)) });
        return json({ ok: true, name: "my app", path: "/dev/my app", write: true });
      }),
    );
    const res = await api.setProjectWrite("my app", true, path);
    expect(res).toEqual({ ok: true, name: "my app", path: "/dev/my app", write: true });
    expect(seen).toEqual([{
      path: path === undefined ? "/api/projects/my%20app" : "/api/projects/my%20app?path=%2Fdev%2Fmy%20app%3F%23%26",
      method: "PATCH", body: { write: true },
    }]);
  });
});

describe("parseErrorBody", () => {
  it("reads a plain string detail", () => {
    expect(parseErrorBody('{"detail":"nope"}', "500 x")).toEqual({ detail: "nope" });
  });
  it("reads a structured {code, reason} detail — never '[object Object]'", () => {
    expect(parseErrorBody('{"detail":{"code":"denied","reason":"secret-like path"}}', "403 x")).toEqual({
      detail: "secret-like path",
      code: "denied",
    });
    expect(parseErrorBody('{"detail":{"code":"timeout"}}', "504 x")).toEqual({ detail: "timeout", code: "timeout" });
  });
  it("reads a validation-error list", () => {
    expect(parseErrorBody('{"detail":[{"msg":"field required"}]}', "422 x")).toEqual({ detail: "field required" });
  });
  it("falls back to the raw text, then the status", () => {
    expect(parseErrorBody("Bad Gateway", "502 x")).toEqual({ detail: "Bad Gateway" });
    expect(parseErrorBody("", "502 Bad Gateway")).toEqual({ detail: "502 Bad Gateway" });
  });
});

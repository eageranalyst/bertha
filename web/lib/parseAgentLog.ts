// The container's stdout for a code turn is a mix of our own echo
// lines (git/push output, PR URL, FACTORY_* markers) and OpenCode's
// NDJSON event stream. This turns that raw blob into segments a
// component can render sensibly instead of dumping it as one wall of
// text -- plain lines stay plain (ANSI codes stripped), and
// recognized OpenCode events (tool calls, model text) become
// structured blocks. step_start/step_finish and empty text events are
// pure noise and are dropped entirely; anything else JSON-shaped but
// unrecognized falls back to being shown as a plain line rather than
// silently disappearing.

// Matches a real ESC byte (\x1b) or U+241B, the visible "escape
// symbol" glyph some terminals/paste paths substitute for it.
const ANSI_RE = /[\x1b␛]\[[0-9;]*m/g;

/** One item of the agent's to-do list (OpenCode's todowrite tool). */
export interface Todo {
  content: string;
  status: "pending" | "in_progress" | "completed" | "cancelled" | string;
  priority?: string;
}

export interface ToolEvent {
  type: "tool_use";
  tool?: string;
  title?: string;
  status?: string;
  output?: string;
  error?: string;
  diff?: string;
  /** The whole list after a todowrite call. */
  todos?: Todo[];
  /** What the agent passed the tool: a path, pattern, command, issue number... */
  input?: Record<string, unknown>;
}

export interface TextEvent {
  type: "text";
  text: string;
}

/** OpenCode's summary when it compacts a long conversation to free context. */
export interface CompactionEvent {
  type: "compaction";
  text: string;
}

export type AgentEvent = ToolEvent | TextEvent | CompactionEvent;

// OpenCode doesn't mark compaction summaries, but always writes them from one
// fixed template; these headings together only appear in that.
export function isCompactionSummary(text: string): boolean {
  return text.startsWith("## Objective") && text.includes("## Work State") && text.includes("## Next Move");
}

/** How a turn ended, in words, from the entrypoint's FACTORY_* markers. */
export interface TurnOutcome {
  failed: boolean;
  headline: string;
  /** The error itself, when there is one (a provider's message, say). */
  detail?: string;
  notes: string[];
  tokens?: number;
  /** The marker lines and end-of-turn output it was read from. */
  raw: string;
}

export type AgentLogSegment =
  | { kind: "plain"; text: string }
  | { kind: "event"; event: AgentEvent }
  /** Cloning and installing, before the agent starts. */
  | { kind: "setup"; text: string }
  /** A continuation: the agent resumed in a further run. */
  | { kind: "run"; run: number; model: string }
  | { kind: "outcome"; outcome: TurnOutcome };

const RUN_START_RE = /^=== Running agent \(session [^,]*, model (.+), run (\d+)\) ===$/;
const RUN_END_RE = /^=== Run finished \(exit -?\d+, (\w+), (\d+) tokens; turn total (\d+)\) ===$/;
const AGENT_END_RE = /^=== Agent finished \(exit -?\d+\) ===$/;
const MARKER_RE = /^FACTORY_([A-Z_]+)=(.*)$/;

/** The turn's outcome from its markers; null while it's still running. */
export function turnOutcome(markers: Map<string, string>, tokens: number | undefined, raw: string[]): TurnOutcome | null {
  if (!markers.has("DONE")) return null;
  const has = (k: string) => markers.has(k);
  const value = (k: string) => markers.get(k) ?? "";
  const failed = has("AGENT_FAILED");
  const notes: string[] = [];
  let headline: string;
  let detail: string | undefined;
  if (failed) {
    if (has("MODEL_ERROR")) {
      headline = "Failed: the model provider returned an error";
      detail = value("MODEL_ERROR");
    } else if (has("MODEL_UNAVAILABLE")) {
      headline = "Failed: the model server couldn't load the model";
    } else if (has("CONTEXT_TOO_SMALL")) {
      headline = "Failed: the model's context is too small for this turn";
    } else if (has("RUN_TIMED_OUT")) {
      headline = "Failed: the turn ran past its time limit";
    } else if (has("OUTPUT_CAP")) {
      headline = "Failed: the model spent its whole output allowance thinking, without acting";
    } else if (has("SPEC_MISSING")) {
      headline = "Failed: the agent didn't write the spec";
    } else if (has("PUSH_FAILED")) {
      headline = "Failed: couldn't push the branch to GitHub";
      detail = value("PUSH_FAILED").trim() || undefined;
    } else if (has("LOOP")) {
      headline = "Failed: the agent kept retrying something that fails";
      detail = value("LOOP");
    } else if (has("STEP_LIMIT")) {
      headline = "Failed: the agent ran out of steps before finishing";
    } else {
      headline = "Failed: the agent stopped with an error";
    }
    if (has("PUSHED")) notes.push("The changes it made were pushed to the branch, so nothing is lost.");
  } else if (has("PR_NUMBER")) {
    headline = `Finished: opened pull request #${value("PR_NUMBER")}`;
  } else if (has("PUSHED")) {
    headline = "Finished: pushed its changes to the branch";
  } else if (has("DRY_RUN")) {
    headline = "Finished";
  } else if (has("NO_CHANGES")) {
    headline = "Finished with no changes to push";
  } else {
    headline = "Finished";
  }
  if (has("STEP_LIMIT") && !headline.includes("steps")) notes.push("It used all its steps.");
  if (has("CONTINUE_STOPPED")) notes.push(`Not continued further: ${value("CONTINUE_STOPPED")}.`);
  if (has("PR_CREATE_FAILED")) notes.push("Couldn't open the pull request; the next turn tries again.");
  if (has("SPEC_DISCARDED")) notes.push(`Changes outside the spec were discarded: ${value("SPEC_DISCARDED").trim()}`);
  if (has("DEPS_FAILED")) notes.push(`Installing dependencies failed (${value("DEPS_FAILED")}).`);
  return { failed, headline, detail, notes, tokens, raw: raw.join("\n") };
}

function toToolEvent(obj: any): ToolEvent {
  const part = obj?.part ?? {};
  const state = part.state ?? {};
  const diff =
    typeof state.metadata?.diff === "string" ? state.metadata.diff : state.metadata?.filediff?.patch;
  return {
    type: "tool_use",
    tool: part.tool,
    title: state.title,
    status: state.status,
    output: state.output ?? state.metadata?.output,
    error: state.error,
    diff,
    todos: part.tool === "todowrite" ? toTodos(state.input?.todos ?? state.metadata?.todos) : undefined,
    input: state.input && typeof state.input === "object" ? state.input : undefined,
  };
}

function toTodos(value: unknown): Todo[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value
    .filter((t) => t && typeof t.content === "string")
    .map((t) => ({ content: t.content, status: String(t.status ?? "pending"), priority: t.priority }));
}

/**
 * The agent's most recent to-do list in these turns' outputs (oldest first),
 * and whether its conversation was compacted since: after a compaction the
 * agent may carry on without updating a list it can no longer see.
 */
export function latestTodos(outputs: string[]): { todos: Todo[]; stale: boolean } | null {
  let todos: Todo[] | null = null;
  let stale = false;
  for (const output of outputs) {
    for (const seg of parseAgentLog(output)) {
      if (seg.kind !== "event") continue;
      if (seg.event.type === "tool_use" && seg.event.todos) {
        todos = seg.event.todos;
        stale = false;
      } else if (seg.event.type === "compaction" && todos) {
        stale = true;
      }
    }
  }
  return todos ? { todos, stale } : null;
}

export function parseAgentLog(raw: string): AgentLogSegment[] {
  const segments: AgentLogSegment[] = [];
  let plainBuffer: string[] = [];
  // Before the first run starts, plain lines are workspace setup.
  let started = false;
  // After the last run, plain lines are the push and PR output.
  let ended = false;
  const markers = new Map<string, string>();
  const endLines: string[] = [];
  let tokens: number | undefined;

  function flushPlain() {
    const text = plainBuffer.join("\n").trim();
    if (text) segments.push({ kind: started ? "plain" : "setup", text });
    plainBuffer = [];
  }

  for (const rawLine of raw.split("\n")) {
    const line = rawLine.replace(ANSI_RE, "");
    const trimmed = line.trim();
    if (!trimmed) continue;

    if (trimmed.startsWith("{") && trimmed.endsWith("}")) {
      let obj: unknown;
      try {
        obj = JSON.parse(trimmed);
      } catch {
        obj = null;
      }
      const type = (obj as { type?: string } | null)?.type;
      if (type === "step_start" || type === "step_finish") {
        continue; // noise, drop entirely
      }
      if (type === "error") {
        // The model's error: the turn's outcome says it in words, with this inside.
        endLines.push(trimmed);
        continue;
      }
      if (type === "text") {
        const text = ((obj as { part?: { text?: string } }).part?.text ?? "").trim();
        if (!text) continue; // empty text event, drop entirely
        flushPlain();
        segments.push({
          kind: "event",
          event: isCompactionSummary(text) ? { type: "compaction", text } : { type: "text", text },
        });
        continue;
      }
      if (type === "tool_use") {
        flushPlain();
        segments.push({ kind: "event", event: toToolEvent(obj) });
        continue;
      }
      // JSON but not a recognized shape -- fall through to plain so
      // nothing silently vanishes.
    }

    const runStart = trimmed.match(RUN_START_RE);
    if (runStart) {
      flushPlain();
      started = true;
      const run = Number(runStart[2]);
      if (run > 1) segments.push({ kind: "run", run, model: runStart[1].replace(/^[^/]+\//, "") });
      continue;
    }
    const runEnd = trimmed.match(RUN_END_RE);
    if (runEnd) {
      tokens = Number(runEnd[3]);
      endLines.push(trimmed);
      continue;
    }
    const marker = trimmed.match(MARKER_RE);
    if (marker) {
      markers.set(marker[1], marker[2]);
      endLines.push(trimmed);
      continue;
    }
    if (AGENT_END_RE.test(trimmed)) {
      flushPlain();
      ended = true;
      endLines.push(trimmed);
      continue;
    }
    if (ended) {
      endLines.push(line);
      continue;
    }

    plainBuffer.push(line);
  }
  flushPlain();
  const outcome = turnOutcome(markers, tokens, endLines);
  if (outcome) segments.push({ kind: "outcome", outcome });
  else if (endLines.length) segments.push({ kind: started ? "plain" : "setup", text: endLines.join("\n") });
  return segments;
}

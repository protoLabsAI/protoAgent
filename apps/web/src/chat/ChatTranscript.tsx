import { Button, Chip, Empty } from "@protolabsai/ui/primitives";
import { Spinner } from "@protolabsai/ui/data";
import { Conversation, Message } from "@protolabsai/ui/ai";
import { TerminalSquare } from "lucide-react";
import { memo, useMemo, useRef } from "react";
import { createPortal } from "react-dom";

import type { ChatMessage, QueuedSteer, RuntimeStatus } from "../lib/types";
import type { SessionStatus } from "./chat-store";
import { ChatMessageView, type ChatMessageActions } from "./ChatMessageView";
import { hideDismissedToolCalls } from "./dismissedToolCalls";
import { HomeAnnouncer, HomeDivider, homeDividers, useHomeNewAnchor, useHomeToday } from "./HomeDividers";
import { useStreamFollow } from "./streamFollow";
import { keepStableModels, mapUndoTurns, TurnUndoFeed, useTurnUndoStore, type TurnUndoModel } from "./turnUndo";
import { useSessionFeedback } from "./useSessionFeedback";
import { STARTER_PROMPTS } from "./starterPrompts";

type ChatTranscriptProps = {
  home?: boolean;
  /** Home only: this pane is the one the operator is looking at. Gates the announcer and
   *  freezes the "N new" divider while it stays open. */
  homeOpen?: boolean;
  /** Home only: `last_read_at` from `GET /api/home` (null = never read). */
  homeLastReadAt?: string | null;
  sessionId: string;
  messages: ChatMessage[];
  dismissedToolCalls: Set<string>;
  actions: ChatMessageActions;
  /** Everything queued into a running turn — steers into this browser's stream AND
   *  interjections into an attended server turn (those carry `serverTaskId`). */
  steerQueue: QueuedSteer[];
  serverTurnLabel: string | null;
  status: SessionStatus;
  onCancelDelegation: (id: string) => void;
  onDismissToolCall: (id: string) => void;
  onCancelSteer: (id: string) => void;
  onStarterPrompt?: (text: string) => void;
  starterPrompts?: Readonly<RuntimeStatus["starter_prompts"]>;
  /** Opens Settings ▸ Chat on the Starter prompts editor. When set (and starters are shown),
   *  a quiet "Edit suggestions" link appears under the chips. The slot owns the navigation —
   *  this stays presentational. Omitted (or an empty list) ⇒ no link. */
  onEditStarterPrompts?: () => void;
  /** Bumped on every send: re-pins the transcript to the bottom (it always follows a send). */
  followSignal?: number;
  /** A form/question/approval is open on this thread: a queued message is held until it is
   *  answered (the parked turn makes no model call, so the queue cannot drain, #5106). */
  formOpen?: boolean;
  /** Put text into the composer's draft without sending (a turn result's "Ask Engineer to
   *  revert it"). Omitted ⇒ that action is not offered. */
  onDraft?: (text: string) => void;
};

/** Why a queued message is waiting (#5106). Informational, never an error: the message is
 *  safe, and these say when the agent will read it. */
export const QUEUED_STEER_LABEL = "Queued behind a running step. It will be read at the next model call.";
export const HELD_STEER_LABEL = "Held until the open form is answered.";

type TranscriptMessageRowProps = {
  message: ChatMessage;
  dismissedToolCalls: Set<string>;
  actions: ChatMessageActions;
  onCancelDelegation: (id: string) => void;
  onDismissToolCall: (id: string) => void;
  activityLabel?: string | null;
  turnResult?: TurnUndoModel;
  onDraft?: (text: string) => void;
};

const TranscriptMessageRow = memo(function TranscriptMessageRow({
  message,
  dismissedToolCalls,
  actions,
  onCancelDelegation,
  onDismissToolCall,
  activityLabel,
  turnResult,
  onDraft,
}: TranscriptMessageRowProps) {
  // Filtering a dismissed card creates a derived message object. Retain that identity until
  // either its source row or the dismissal set changes, so another row's stream cannot make
  // this settled row expensive again.
  const visibleMessage = useMemo(
    () => hideDismissedToolCalls(message, dismissedToolCalls),
    [dismissedToolCalls, message],
  );
  if (message.protoagent_directive_withdrawn) {
    return <Message role="system"><span>{message.content}</span></Message>;
  }
  return (
    <ChatMessageView
      message={visibleMessage}
      onCancelDelegation={onCancelDelegation}
      onDismissToolCall={onDismissToolCall}
      actions={actions}
      activityLabel={activityLabel}
      turnResult={turnResult}
      onDraft={onDraft}
    />
  );
});

// Keep the transcript outside the controlled composer's render path. In long chats the
// message tree contains expensive markdown, reasoning, and tool cards; a draft keystroke
// must not revisit that settled tree when none of these props changed (#3087).
/** The live message a server-fired turn is streaming into (the bus preview, #2361): the
 *  last assistant message still streaming. Its own spinner carries the turn's label. */
export function liveServerTurnMessageId(messages: ChatMessage[], serverTurnLabel: string | null): string | null {
  if (!serverTurnLabel) return null;
  const last = messages[messages.length - 1];
  return last && last.role === "assistant" && last.status === "streaming" ? (last.id ?? null) : null;
}

export const ChatTranscript = memo(function ChatTranscript({
  home = false,
  homeOpen = false,
  homeLastReadAt,
  sessionId,
  messages,
  dismissedToolCalls,
  actions,
  steerQueue,
  serverTurnLabel,
  status,
  onCancelDelegation,
  onDismissToolCall,
  onCancelSteer,
  onStarterPrompt,
  starterPrompts = STARTER_PROMPTS,
  onEditStarterPrompts,
  followSignal = 0,
  formOpen = false,
  onDraft,
}: ChatTranscriptProps) {
  const feedback = useSessionFeedback(sessionId, messages, actions.incognito);
  const feedbackActions = useMemo(() => feedback.available ? { ...actions, feedback } : actions, [actions, feedback]);
  const rootId = `pl-conv-${sessionId}`;
  const follow = useStreamFollow(rootId, followSignal);
  // The transcript is the one record of "settled": once a queued message's id is in it (the
  // agent consumed it and a marker or reconcile placed it), it is a normal user message and
  // must not ALSO render as pending. The slot prunes its queue to match; this keeps the one
  // render between the two from showing the message twice.
  const pending = useMemo(() => {
    if (!steerQueue.length) return steerQueue;
    const settled = new Set(messages.map((message) => message.id));
    return steerQueue.filter((queued) => !settled.has(queued.id));
  }, [messages, steerQueue]);
  // One activity cue per server-fired turn: once it has a live message, the label moves onto
  // that message's spinner and the standalone indicator below stands down. (The indicator
  // predates the live preview, when such a turn showed nothing else at all.)
  const liveId = liveServerTurnMessageId(messages, serverTurnLabel);
  // Home only (#5545): day labels and the "N new" line above the first unread entry. Every
  // other session gets `null` here and renders exactly the rows it always did.
  const today = useHomeToday(home);
  const newAnchor = useHomeNewAnchor(home && homeOpen, homeLastReadAt);
  // Per-turn Undo (engineer-workspace §4.6): the undo journal paired with this transcript's
  // turns. Never in Home. It does NOT need the code pane (#6070): the undo routes only need the
  // filesystem tools, and TurnResult hides its pane links itself while the pane is off. With
  // the filesystem tools off the journal read 404s and no block renders.
  const undoOn = !home;
  const undoRows = useTurnUndoStore((s) => s.rows[sessionId]);
  const undoGroups = useTurnUndoStore((s) => s.groups);
  const stableResults = useRef<Map<string, TurnUndoModel> | null>(null);
  const turnResults = useMemo(() => {
    const next = undoOn ? mapUndoTurns(sessionId, messages, undoRows, undoGroups) : null;
    stableResults.current = keepStableModels(stableResults.current, next);
    return stableResults.current;
  }, [undoOn, sessionId, messages, undoRows, undoGroups]);
  const lastMessage = messages[messages.length - 1];
  const settleKey = `${messages.length}:${lastMessage?.status ?? ""}`;
  const dividers = useMemo(
    () => (home ? homeDividers(messages, { lastReadAt: newAnchor, now: today }) : null),
    [home, messages, newAnchor, today],
  );
  return (
    // autoScroll off: the DS follower unpinned itself when a card grew right after its own
    // follow scroll (B6) — `useStreamFollow` owns following and the jump button instead.
    <Conversation id={rootId} autoScroll={false}>
      {/* On the phone the shell header's visible "Home" title is the <h2> (MobileShell), and
          mobile-shell.css drops this visually-hidden one so the heading is not announced twice. */}
      {home && <h2 className="conversations-tab__sr chat-home-heading">Home</h2>}
      {home && <HomeAnnouncer messages={messages} open={homeOpen} />}
      {undoOn ? <TurnUndoFeed sessionId={sessionId} settleKey={settleKey} /> : null}
      {feedback.error ? <p role="alert">{feedback.error}</p> : null}
      {messages.length === 0 && home ? (
        <Empty>Your agent posts briefs, alerts and results here. Reply any time.</Empty>
      ) : messages.length === 0 ? (
        <Empty icon={<TerminalSquare />} title={starterPrompts.length ? "Try one of these" : undefined}>
          {starterPrompts.length ? (
            <>
              <div className="chat-starter-prompts" style={{ display: "grid", gap: 8, maxWidth: "100%", textAlign: "left" }}>
                {starterPrompts.map(({ label, prompt, note }) =>
                  onStarterPrompt ? (
                    <Chip key={label} block label={label} note={note} onClick={() => onStarterPrompt(prompt)} />
                  ) : (
                    <Chip key={label} block label={label} note={note} />
                  ),
                )}
              </div>
              {/* Quiet pointer to where these chips are configured (Settings ▸ Chat). Only shown
                  when the slot wires navigation — an empty list means the operator turned
                  suggestions off, and there'd be no chips to edit anyway. */}
              {onEditStarterPrompts ? (
                <div style={{ marginTop: 4, textAlign: "left" }}>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    data-testid="edit-starter-prompts"
                    onClick={onEditStarterPrompts}
                  >
                    Edit suggestions
                  </Button>
                </div>
              ) : null}
            </>
          ) : null}
        </Empty>
      ) : (
        messages.flatMap((message, index) => {
          const row = (
            <TranscriptMessageRow
              key={message.id || `${message.role}-${message.createdAt}`}
              // Dismissed cards are stripped only for this client's view; the store and
              // backend history retain the complete turn.
              message={message}
              dismissedToolCalls={dismissedToolCalls}
              onCancelDelegation={onCancelDelegation}
              onDismissToolCall={onDismissToolCall}
              actions={feedbackActions}
              activityLabel={liveId && message.id === liveId ? serverTurnLabel : null}
              turnResult={message.id ? turnResults?.get(message.id) : undefined}
              onDraft={onDraft}
            />
          );
          const divider = dividers?.[index];
          // One flat keyed list: a divider is its row's sibling, so adding or dropping one
          // never remounts the message below it.
          return divider ? [<HomeDivider key={`divider-${row.key}`} slot={divider} />, row] : [row];
        })
      )}
      {pending.map((queued) => (
        /* Optimistic queued bubble: cancellation either removes it before consumption or
           lets the server's consumed marker settle it into the transcript. A server-turn
           interjection is the same thing sent to a turn this browser isn't streaming — the
           server drains both from one steering queue at the next model call — so it gets
           the same ✕ and the same reason. */
        <Message
          key={queued.id}
          role="user"
          queued
          queuedLabel={formOpen ? HELD_STEER_LABEL : QUEUED_STEER_LABEL}
          onCancel={() => onCancelSteer(queued.id)}
        >
          <span className="chat-user-text">{queued.text}</span>
        </Message>
      ))}
      {serverTurnLabel && status !== "streaming" && !liveId ? (
        /* A server-owned background turn cannot stream through this browser connection,
           so keep its activity visible until the resumed result arrives. */
        <Message role="assistant">
          <span className="chat-server-turn">
            <Spinner size={15} /> {serverTurnLabel}
          </span>
        </Message>
      ) : null}
      {follow.wrap && !follow.pinned
        ? createPortal(
            // The DS jump-to-latest, verbatim (class, glyph, label), portaled into the wrap
            // that positions it — so its styling and the HITL hide rule keep applying.
            <button type="button" className="pl-convo__jump" aria-label="Jump to latest" onClick={follow.jump}>
              <svg
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.8"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden
              >
                <path d="M8 3v10M3.5 8.5L8 13l4.5-4.5" />
              </svg>
            </button>,
            follow.wrap,
          )
        : null}
    </Conversation>
  );
});

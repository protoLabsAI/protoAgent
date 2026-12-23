import { Button, Card } from "@protolabsai/ui/primitives";
import { Message, MessageAction, MessageActions } from "@protolabsai/ui/ai";
import { Dialog, Tooltip } from "@protolabsai/ui/overlays";
import { Spinner } from "@protolabsai/ui/data";
import { Input } from "@protolabsai/ui/forms";
import { ArrowDownToLine, ArrowRight, Bot, CalendarClock, Check, ChevronDown, CircleSlash, Clock, Coins, Copy, FileText, GitBranch, Gauge, History, PauseCircle, RotateCcw, Sparkles, Timer, ThumbsUp, ThumbsDown, Workflow, X } from "lucide-react";
import { useState } from "react";

import { useQuery } from "@tanstack/react-query";

import { StreamingPreview } from "../artifacts/StreamingPreview";
import { openDocument } from "../docviewer";
import { slashCommandName } from "../ext/slashRegistry";
import { loadBackgroundReport } from "../lib/api";
import type { FeedbackTurn } from "../lib/api/feedback";
import { runtimeStatusQuery } from "../lib/queries";
import {
  costAriaLabel,
  costPrefix,
  costTipLabel,
  costTipSub,
  isSubscriptionProvider,
  usageTipNote,
} from "./costLabel";
import { useUI } from "../state/uiStore";
import type { ChatMessage, ChatPart, ComponentSpec, ContextWindow, FormResponseDisplay, TurnUsage } from "../lib/types";
import { ChatComponent } from "./ChatComponent";
import { DelegateProgressView } from "./DelegateProgressView";
import { hideDanglingMarker } from "./danglingMarker";
import { Markdown } from "./LazyMarkdown";
import { DecisionTranscript } from "./HitlDisplay";
import { HomeAlertCard } from "./HomeAlertCard";
import { isHomeSessionId, quoteEntry, replyContext, replyToHomeEntry } from "./homeReply";
import { NoteCard } from "./NoteCard";
import { openEvalCaseEditor } from "./EvalCaseEditor";
import { openPromptViewer } from "./PromptViewer";
import { openRunInspector } from "../runs/store";
import { ReasoningCard } from "./ReasoningCard";
import { useRevealedText } from "./revealText";
import { ToolCalls } from "./ToolCalls";
import { TurnResult } from "./TurnResult";
import type { TurnUndoModel } from "./turnUndo";
import { WorkBlock, findInlineArtifactRef, inlineArtifactPreview, spotlightToolId } from "./WorkBlock";
import { loadFullScheduledResult } from "./fullScheduledResult";
import { foldPlan, toolsForGroup } from "./parts";
import { plainPreviewText, rendersAsResultCard, serverResultLabel, serverResultPreview } from "./server-turn-store";
import { useBackgroundJob } from "./backgroundJobStore";
import { STATE_LABEL, briefSummary, delegationState } from "./delegation";
import type { SessionFeedbackActions } from "./useSessionFeedback";
import { validThumbnails } from "./imageThumbnails";
import { readKey, writeKey } from "../lib/storage";

// Optional per-message action row (copy / fork / regenerate). Omit it (e.g. the palette
// chat) and no actions render. Each callback is independently optional.
export type ChatMessageActions = {
  feedback?: SessionFeedbackActions;
  copiedId?: string | null;
  // Session the message belongs to — lets View prompt (#2843) fetch the history
  // breakdown alongside the captured prompt.
  sessionId?: string;
  onCopy?: (m: ChatMessage) => void;
  onFork?: (m: ChatMessage) => void;
  onRewind?: (m: ChatMessage) => void;
  onRegenerate?: (id: string) => void;
  // Remove a local-only errored turn from the transcript (#1695) — the error bubble is
  // display-only (not backend history), so a reload clears it; this offers a dismiss in place.
  onDismiss?: (id: string) => void;
  lastAssistantId?: string;
  regenDisabled?: boolean;
  // The conversational tail (chat/parts.rewindableTailId): "Rewind to here" hides on
  // it — discarding "everything below" the tail is a no-op behind a destructive
  // confirm, which reads as either scary or broken (Josh, 2026-08-10).
  rewindTailId?: string;
  // Incognito sessions retain no prompt snapshots BY DESIGN — offering "View prompt"
  // there 404s and reads as data loss instead of privacy working (#2484).
  incognito?: boolean;
};

// The single chat message renderer (ADR 0035) — shared by the main chat (ChatSurface) and the
// palette chat (PaletteChat) so they never drift. Renders one user/assistant/system message:
// live ordered `parts` (text↔tool interleave, WorkBlock fold) or the history-loaded grouped
// fallback, plus the streaming loader, inline components, the background-report chip, and the
// optional action row. Streaming state is read from `message.status`.
export function ChatMessageView({
  message,
  onCancelDelegation,
  onDismissToolCall,
  actions,
  activityLabel,
  turnResult,
  onDraft,
}: {
  message: ChatMessage;
  onCancelDelegation?: (id: string) => void;
  /** Dismiss a settled CANCELLED delegation card from this client's transcript (local-only —
   *  the backend history is never mutated). Threaded to ToolCalls, which gates the × to
   *  cancelled delegations; when omitted, no dismiss affordance renders. */
  onDismissToolCall?: (id: string) => void;
  actions?: ChatMessageActions;
  /** A server-fired turn's label ("responding to background reports…"), shown beside this
   *  live message's own activity spinner — so the turn has ONE cue, not two. */
  activityLabel?: string | null;
  /** This turn changed files (the undo journal, chat/turnUndo.ts): its result block — the
   *  changed files with Undo / Redo (TurnResult, engineer-workspace §4.6). */
  turnResult?: TurnUndoModel;
  /** Put text into this chat's draft (the turn result's "Ask Engineer to revert it"). */
  onDraft?: (text: string) => void;
}) {
  // A turn PAUSED on the operator (#3946) keeps status "streaming" — the server still owns
  // it — but nothing is producing, so it renders settled-and-waiting, not live: no
  // spinner, no streaming placeholder, and a "waiting for your input" cue instead.
  const paused = message.status === "streaming" && message.paused === true;
  const streaming = message.status === "streaming" && !paused;
  // A background reply that arrived COMPLETE over the live bus (#4247) replays as a short
  // client-side reveal so it reads like a stream instead of landing as one block. The hook
  // returns the full text at once for everything else (history, unmarked, reduced-motion),
  // so this is inert for normal messages. Called unconditionally, before the early returns
  // below, to respect the rules of hooks. `revealStreaming` folds the reveal into the same
  // affordance/footer gating the live stream already uses.
  const { shown: revealShown, revealing } = useRevealedText(message.id ?? "", message.content);
  const revealStreaming = streaming || revealing;
  // Per-turn token/cost footer is an opt-out display pref (Settings ▸ Chat, #1372).
  const showChatUsage = useUI((s) => s.showChatUsage);
  // An issued slash command (/goal …) renders as a distinct user bubble (subtle tint /
  // monospace / "/" badge) so it reads as a command in history, to operator and agent (#1529).
  const userSlashCmd = message.role === "user" ? slashCommandName(message.content) : null;
  // Literal user text — a monospace "/command" chip when it's a slash command, else plain
  // whitespace-preserving text. Shared by the ordered-parts and history render paths.
  const renderUserText = (text: string, key?: string) =>
    slashCommandName(text) ? (
      <span className="chat-user-text chat-slash-cmd" key={key}>
        <span className="chat-slash-badge" aria-hidden>
          /
        </span>
        <span className="chat-slash-body">{text.replace(/^\s*\//, "")}</span>
      </span>
    ) : (
      <span className="chat-user-text" key={key}>
        {text}
      </span>
    );
  // Background-agent report (ADR 0050 → ADR 0070 D4 → #2923): a finished job's report renders
  // as a dedicated CHIP — none of the streaming/parts machinery below applies (BackgroundWatch
  // injects it display-only: role "system", plain content, never streams).
  if (message.report) {
    return <BackgroundReportCard message={message} report={message.report} />;
  }
  // Scheduled-task result (#2990): a fire's outcome delivered back to the chat that set
  // the schedule up. First fire → a full ScheduledReportCard (calendar/clock icon, distinct
  // from the background FileText chip); recurring re-fires → a compact one-line ScheduledChip
  // so an hourly check can't fill the thread. Injected display-only, like the report card.
  if (message.scheduled) {
    // In Home the result offers "Reply" (#5545): it quotes the report into Home's composer.
    const homeSessionId = isHomeSessionId(actions?.sessionId) ? actions.sessionId : undefined;
    return message.scheduled.collapse ? (
      <ScheduledChip message={message} scheduled={message.scheduled} homeSessionId={homeSessionId} />
    ) : (
      <ScheduledReportCard message={message} scheduled={message.scheduled} homeSessionId={homeSessionId} />
    );
  }
  // Home entry (#5545): a brief, an alert or a decision pointer the server wrote into Home's
  // thread renders as one HomeAlertCard, whatever role the stored message carries.
  if (message.home?.kind) {
    return <HomeAlertCard message={message} home={message.home} sessionId={actions?.sessionId} />;
  }
  // Server-initiated RESULT (#3028): a SETTLED scheduled fire, watch reaction, or autonomous
  // wake carries an `origin` tag (set by ChatResumeWatch — the live streaming preview does NOT,
  // so an in-flight turn still renders full-size). These are visually secondary to the operator's
  // own turns, so they collapse into the same raised, expandable card a scheduled result uses
  // instead of a full-size bubble.
  // Not a turn answering background reports or a delegate's result: that is the conversation
  // itself, and it settles in place as the message the reader was already reading.
  if (message.role === "assistant" && rendersAsResultCard(message.origin) && message.status !== "streaming") {
    return <ServerResultRaisedCard message={message} onCancelDelegation={onCancelDelegation} onDismissToolCall={onDismissToolCall} />;
  }
  // The lead's OUTGOING delegation ask (#3042) → ONE compact row: who, whether it runs in
  // the background, the lead's one-line summary and its live status, with the full prompt
  // behind "Show brief". The prompt is written for the delegate — it restates everything,
  // because the delegate can't see this chat — so as a chat bubble it was a wall of text the
  // operator didn't write and rarely needs. The delegate's REPLY stays its own message.
  if (message.role === "assistant" && message.addressedTo && !message.author) {
    return <DelegationRow message={message} />;
  }
  // The footer meta row: the per-turn usage stats and the sent time share ONE row under an
  // answer instead of stacking on two. User bubbles carry no footer at all: the sent time lives
  // only under the answer. Streaming turns show neither until they settle (no final receipt yet).
  const showUsage =
    showChatUsage && message.role === "assistant" && !revealStreaming && Boolean(message.usage || message.contextWindow);
  const sentStamp =
    !revealStreaming && message.role === "assistant" ? sentTimestamp(message.createdAt) : null;
  // A turn the operator STOPPED (#4076) says so on replay too — a quiet marker in the same
  // footer row, so a transcript that ends mid-thought reads as stopped, not as finished.
  const stoppedMark = !revealStreaming && message.role === "assistant" && message.stopped === true;
  // Resolved ONCE: this message's turn row (rating/note), or undefined when it isn't rateable
  // (incognito, or a turn with no recorded telemetry). Drives both the pinned state and the
  // thumbs controls below — the hook join runs a single time per render.
  const feedback = actions?.feedback;
  const feedbackTurn = feedback?.resolve(message);
  // A submitted HITL form answer (#4259): the user message carries a presentation-only label
  // map, so render a compact key/value card instead of its raw resume JSON. Guarded to a user
  // message with at least one labelled field — a legacy message without the map, or an empty /
  // malformed one, falls through to the normal text path below (we never sniff arbitrary JSON).
  const formResponseDisplay = renderableFormResponse(message);
  // A LOCAL system note can carry a structured `component` (same component-v1 shape the
  // agent's inline parts use) to render as a neutral in-thread card instead of the toned
  // `.chat-note` markdown alert — so slash-command output like /usage sits in the thread
  // like the component cards agent turns emit. Only a role-"system" message with a
  // well-formed spec qualifies; a malformed one (e.g. `{}`) falls through to today's note
  // rendering, with `content` still the plain-markdown fallback for export/copy/search.
  const systemNoteComponent =
    message.role === "system" && isRenderableComponent(message.component) ? message.component : null;
  // Every other system message that reaches this render is a local note (reports and
  // delegation rows returned earlier): it renders as a NoteCard, not a toned banner.
  const systemNote = message.role === "system" && !systemNoteComponent;
  return (
    <Message
      role={message.role}
      streaming={revealStreaming}
      // A user turn a frame's send-to-chat bridge started (ADR 0118 D4): the DS Message `origin`
      // slot renders a small "from ‹title›" line on its own block above the text, so the operator
      // can tell it apart from one they typed. It is still a normal, visible user message; the
      // label is the only thing that changes. Both frame origins — an inline artifact (S10b) and a
      // plugin component (S12b) — render the same line; the label falls back to the artifact id
      // or the component kind when no title was supplied. Title/kind are model/plugin-authored →
      // React text, never markup.
      origin={
        message.role === "user" && message.sentVia
          ? {
              icon: <Sparkles size={12} />,
              label: `from ${
                message.sentVia.title ||
                (message.sentVia.via === "component" ? message.sentVia.kind : message.sentVia.artifact_id)
              }`,
            }
          : undefined
      }
      className={
        // A system note rendering a structured component → neutral .chat-note-card (NO
        // tone accent), so it sits in the thread like an agent's component card rather than
        // the toned .chat-note alert.
        systemNoteComponent
          ? "chat-note-card"
          : // Any other system message here is a local note → compact .chat-note card; the
            // tone modifier is appended only when set, so neutral notes still get the
            // styling. (Report messages returned above.)
            message.role === "system"
            ? `chat-note${message.noteTone ? ` chat-note--${message.noteTone}` : ""}`
            : // An issued slash command → distinct .chat-slash-msg user bubble (#1529).
              userSlashCmd
              ? "chat-slash-msg"
              : undefined
      }
    >
      {message.role === "user" ? <MessageImages attachments={message.attachments} /> : null}
      {/* An `@<name>`-addressed answer (#3042) is this participant's own words, not the
          lead agent's paraphrase of them — say whose. The role stays "assistant" so every
          other renderer is untouched; the chip is the only thing that changes. */}
      {message.role === "assistant" && message.author?.name ? (
        <div className="chat-author">
          <Bot size={13} aria-hidden />
          <span className="chat-author-name">{message.author.name}</span>
        </div>
      ) : null}
      {message.reasoning && !(message.parts && message.parts.length) ? (
        // History-loaded turns have no ordered parts — fall back to the flat collapsed
        // reasoning card. Live turns render reasoning inline via parts.
        <ReasoningCard text={message.reasoning} streaming={streaming && !message.content} />
      ) : null}
      {systemNoteComponent ? (
        // The structured card stands in for the markdown body; `content` remains the
        // plain-markdown fallback the message still carries for export/copy/search.
        <ChatComponent spec={systemNoteComponent} />
      ) : systemNote ? (
        <NoteCard message={message} />
      ) : formResponseDisplay ? (
        <FormResponseCard display={formResponseDisplay} />
      ) : message.parts && message.parts.length ? (
        (() => {
          // Fold the intermediate reason→tool timeline behind ONE WorkBlock so the answer
          // leads — but ONLY when the turn interleaves reasoning WITH tools (the forever-stack
          // case). Tool-only / reasoning-only turns keep their inline cards; a plain turn is
          // just the answer. The "answer" is the trailing run of text parts; everything before
          // it is the work. User messages carry only text.
          const parts = message.parts!;
          // The "answer" is the trailing run of text AND component parts — a component is emitted
          // before its summary text, so it belongs with the answer (above the text), not folded
          // into the work timeline (#1323). Everything before is the work. While STREAMING a folded
          // (reason+tool) turn, foldPlan keeps an ambiguous trailing run as work so it can't flash
          // into the main chat and then jump back into the WorkBlock when the next tool arrives.
          // `leadParts` is text the bubble already showed before the turn folded (a reasoning
          // model's pre-tool sentence): it stays inline above the WorkBlock — never yanked into it.
          const { fold, leadParts, workParts, answerParts } = foldPlan(parts, streaming);
          // S8c handover: while a streaming inline `show_artifact`'s live preview owns the WorkBlock
          // spotlight, the artifact's own inline frame (S7b) must NOT also render in the answer below
          // — two frames would stack and the preview's measured height would be lost to a fresh mount
          // at the ref's own height (the layout jump). So once the ref has landed, pull it out of the
          // answer and hand it to the WorkBlock, which (on `done`) swaps the preview for it seeded
          // with the last measured height. The ref is correlated to the SPOTLIT call by emission order
          // (findInlineArtifactRef over the FULL parts, keyed on the spotlit id) — never the last
          // inline ref in the turn, which in a turn that already rendered an earlier inline artifact
          // would be that OTHER artifact's ref, not this call's. Decided off the SAME spotlit call the
          // preview renders from (spotlightToolId + inlineArtifactPreview) so the suppression and the
          // render can't diverge. Once the turn settles the spotlight is gone and the ref renders
          // normally in the answer.
          // The streaming inline `show_artifact` call that gets the LIVE PREVIEW in the spotlight
          // (ADR 0118 D3, S8c). Derived for BOTH the folded and unfolded paths off the SAME spotlit
          // call, so the folded WorkBlock and the unfolded render below can never diverge on which
          // tool they preview / hand over. Claude on the OAuth lane sends no reasoning, so its
          // artifact turn never folds (foldPlan needs reasoning AND a tool) — leaving the preview,
          // which only the WorkBlock spotlight hosted, with nowhere to mount (#4121). Gated on
          // `streaming` alone (not `fold && streaming`) so the unfolded case computes it too.
          const spotlitId = streaming ? spotlightToolId(workParts) : undefined;
          const spotlitCall = spotlitId ? message.toolCalls?.find((c) => c.id === spotlitId) : undefined;
          const spotlitPreview = spotlitCall ? inlineArtifactPreview(spotlitCall, message.toolArgs) : null;
          const handoverRef = spotlitId && spotlitPreview ? findInlineArtifactRef(parts, spotlitId) : null;
          const answerToRender = handoverRef
            ? answerParts.filter((p) => !(p.kind === "component" && p.spec === handoverRef))
            : answerParts;
          const renderFinal = handoverRef
            ? (height: number) => (
                <ChatComponent spec={{ ...handoverRef, props: { ...handoverRef.props, height } }} />
              )
            : undefined;
          // The turn's LAST part is the one still streaming: a marker it ends on with nothing
          // after it yet (`**`, `` ` ``, `- `) is held back so it never paints as a literal
          // (danglingMarker.ts). Settled text, and every earlier part, renders verbatim.
          const live = streaming ? parts[parts.length - 1] : undefined;
          const renderText = (part: ChatPart, key: string) => {
            if (part.kind !== "text") return null;
            const text = part === live && message.role !== "user" ? hideDanglingMarker(part.text) : part.text;
            return !text.trim() ? null : message.role === "user" ? (
              renderUserText(text, key)
            ) : (
              <Markdown key={key} streaming={part === live}>{text}</Markdown>
            );
          };
          // Every part is keyed by its index in `parts` (foldPlan keeps the part objects), and
          // lead + work + answer render as ONE keyed list. So when the first tool call folds the
          // turn, the pre-tool sentence that was streaming as the answer becomes a lead part with
          // the SAME key, and React keeps that node in place — no remount, no flicker.
          const keyOf = (part: ChatPart) => `p${parts.indexOf(part)}`;
          const lastWork = workParts[workParts.length - 1];
          const renderInline = (part: ChatPart) =>
            part.kind === "tools" ? (
              <ToolCalls key={keyOf(part)} calls={toolsForGroup(part.ids, message.toolCalls)} streaming={streaming} onCancelDelegation={onCancelDelegation} onDismissToolCall={onDismissToolCall} />
            ) : part.kind === "reasoning" ? (
              part.text.trim() ? (
                // Only the last UNFOLDED work part can still be streaming; a lead part always has
                // more after it.
                <ReasoningCard key={keyOf(part)} text={part.text} streaming={streaming && !fold && part === lastWork} />
              ) : null
            ) : part.kind === "component" ? (
              <ChatComponent key={keyOf(part)} spec={part.spec} />
            ) : (
              renderText(part, keyOf(part))
            );
          return (
            <>
              {[
                ...leadParts.map(renderInline),
                ...(fold
                  ? [<WorkBlock key="work" parts={workParts} toolCalls={message.toolCalls} toolArgs={message.toolArgs} streaming={streaming} renderFinal={renderFinal} />]
                  : [
                      ...workParts.map(renderInline),
                      // Unfolded turns have no WorkBlock, so the live artifact preview (and its S8c
                      // handover to the real inline frame) that the WorkBlock spotlight hosts has no
                      // home. Render it here through the SAME StreamingPreview path so a turn with a
                      // tool call but NO reasoning — Claude on the OAuth lane — still shows the live
                      // preview and hands it over, instead of a plain tool card and no preview (#4121).
                      ...(spotlitPreview
                        ? [
                            <div className="work-spotlight" key="spotlight">
                              <StreamingPreview
                                buffer={spotlitPreview.buffer}
                                kind={spotlitPreview.kind}
                                title={spotlitPreview.title}
                                renderFinal={renderFinal}
                              />
                            </div>,
                          ]
                        : []),
                    ]),
                ...answerToRender.map(renderInline),
              ]}
            </>
          );
        })()
      ) : (
        // History-loaded messages have no ordered parts — keep the grouped layout
        // (tool cards above the text; order isn't recoverable from storage).
        <>
          {message.toolCalls && message.toolCalls.length > 0 ? (
            <ToolCalls calls={message.toolCalls} onCancelDelegation={onCancelDelegation} onDismissToolCall={onDismissToolCall} />
          ) : null}
          {message.content ? (
            message.role === "user" ? (
              renderUserText(message.content)
            ) : revealing ? (
              // Mid-reveal (#4247): show the grown-so-far prefix, hiding any dangling marker
              // its leading edge lands on — exactly as a live stream does.
              <Markdown streaming>{hideDanglingMarker(revealShown)}</Markdown>
            ) : (
              <Markdown streaming={streaming}>{streaming ? hideDanglingMarker(message.content) : message.content}</Markdown>
            )
          ) : null}
        </>
      )}
      {streaming &&
      !(message.parts && message.parts.length) &&
      !message.content &&
      !(message.toolCalls && message.toolCalls.length) &&
      !(message.components && message.components.length) &&
      !message.reasoning ? (
        activityLabel ? (
          <span className="chat-server-turn">
            <Spinner size={15} /> {activityLabel}
          </span>
        ) : (
          <Spinner size={15} />
        )
      ) : null}
      {/* History fallback: a message persisted before component-parts existed renders its
          components here (after the answer). Live turns render them inline via ordered parts
          above — so skip this when any component part is present, to avoid double-rendering. */}
      {message.components && message.components.length > 0 && !message.parts?.some((p) => p.kind === "component")
        ? message.components.map((spec, i) => <ChatComponent key={i} spec={spec} />)
        : null}
      {/* Mid-turn activity cue (#2967): once ANY content has landed, the empty-message spinner
          above never renders again — so a generation pause (between tool calls, during a long
          tool run, while large tool-call args stream) reads as a dead stall. A smaller, subtle
          spinner sits at the BOTTOM of the streaming message: DOM order pushes it below each
          new part as it arrives, and it unmounts when `streaming` flips false. Reasoning-only
          turns are deliberately excluded — their live ReasoningCard already animates. */}
      {streaming && (message.parts?.length || message.content || message.toolCalls?.length) ? (
        <div className="chat-streaming-indicator">
          <Spinner size={12} />
          {activityLabel ? <span className="chat-streaming-label">{activityLabel}</span> : null}
        </div>
      ) : null}
      {message.role === "assistant" && message.decisionId?.trim() ? (
        <DecisionTranscript key={message.decisionId} id={message.decisionId} />
      ) : paused ? (
        <div className="chat-paused-indicator" role="status">
          <PauseCircle size={13} aria-hidden />
          <span>Waiting for your input</span>
        </div>
      ) : null}
      {/* The turn result (engineer-workspace §4.6): changed files, before/after and Undo, at
          the end of a SETTLED assistant turn that changed files. */}
      {turnResult && message.role === "assistant" && !revealStreaming ? (
        <TurnResult model={turnResult} onDraft={onDraft} />
      ) : null}
      {/* Footer meta row (#3458): usage stats and the sent time on one line (see showUsage and
          sentStamp above). System notes and the specialized cards (returned above) never get here. */}
      {showUsage || sentStamp || stoppedMark ? (
        <div className="chat-msg-meta">
          {stoppedMark ? (
            <span className="chat-stopped-mark" data-testid="chat-stopped-mark">
              <CircleSlash size={13} aria-hidden />
              <span>Stopped</span>
            </span>
          ) : null}
          {/* With the usage stats on, the sent time folds INTO the usage hover card (one popover
              for the whole footer); with them off it stands alone with its own tooltip. */}
          {showUsage ? (
            <UsageFooter usage={message.usage} context={message.contextWindow} sent={sentStamp ?? undefined} />
          ) : sentStamp ? (
            <SentTimestamp stamp={sentStamp} />
          ) : null}
        </div>
      ) : null}
      {actions && message.role === "assistant" && !revealStreaming && message.content ? (
        <MessageActions pinned={feedbackTurn?.rating != null}>
          {!actions.incognito && feedback && feedbackTurn ? (
            <FeedbackControls key={`${actions.sessionId}-${message.id}`} turn={feedbackTurn} feedback={feedback} />
          ) : null}
          {!actions.incognito && actions.sessionId && feedbackTurn?.trace_id ? (
            <MessageAction label="Make eval case" icon={<FileText size={14} />}
              disabled={feedback?.pending}
              onClick={() => openEvalCaseEditor({ session_id: actions.sessionId!, trace_id: feedbackTurn.trace_id! })} />
          ) : null}
          {actions.onCopy ? (
            <MessageAction
              label={actions.copiedId === message.id ? "Copied" : "Copy"}
              icon={actions.copiedId === message.id ? <Check size={14} /> : <Copy size={14} />}
              onClick={() => actions.onCopy!(message)}
            />
          ) : null}
          {actions.onFork ? (
            <MessageAction label="Fork from here" icon={<GitBranch size={14} />} onClick={() => actions.onFork!(message)} />
          ) : null}
          {actions.onRewind && message.id !== actions.rewindTailId ? (
            <MessageAction label="Rewind to here" icon={<History size={14} />} onClick={() => actions.onRewind!(message)} />
          ) : null}
          {message.taskId && !actions.incognito ? (
            <MessageAction
              label="View prompt"
              icon={<FileText size={14} />}
              onClick={() => openPromptViewer(message.taskId!, actions.sessionId)}
            />
          ) : null}
          {/* The turn's task id IS its run's root id (#4726): the drawer shows every
              delegation the turn made, with cost, outcome and the why of any failure. */}
          {message.taskId && !actions.incognito ? (
            <MessageAction
              label="View run"
              icon={<Workflow size={14} />}
              onClick={() => openRunInspector(message.taskId!)}
            />
          ) : null}
          {actions.onRegenerate && message.id === actions.lastAssistantId ? (
            <MessageAction
              label="Regenerate"
              icon={<RotateCcw size={14} />}
              disabled={actions.regenDisabled}
              onClick={() => actions.onRegenerate!(message.id!)}
            />
          ) : null}
          {actions.onDismiss && message.status === "error" ? (
            <MessageAction label="Dismiss" icon={<X size={14} />} onClick={() => actions.onDismiss!(message.id!)} />
          ) : null}
        </MessageActions>
      ) : null}
    </Message>
  );
}

function FeedbackControls({ turn, feedback }: { turn: FeedbackTurn; feedback: SessionFeedbackActions }) {
  const [editing, setEditing] = useState(false);
  const [note, setNote] = useState("");
  return <>
    <MessageAction label="Thumbs up" icon={<ThumbsUp size={14} />} active={turn.rating === 1}
      disabled={feedback.pending} onClick={() => { setEditing(false); void feedback.save(turn, turn.rating === 1 ? null : 1); }} />
    <MessageAction label="Thumbs down" icon={<ThumbsDown size={14} />} active={turn.rating === 0}
      disabled={feedback.pending} onClick={() => {
        if (turn.rating === 0) { setEditing(false); void feedback.save(turn, null); }
        else { setNote(""); setEditing(true); void feedback.save(turn, 0); }
      }} />
    {editing ? <form onSubmit={(event) => {
      event.preventDefault();
      if (feedback.pending) return;
      void feedback.save(turn, 0, note);
      setEditing(false);
    }}>
      <Input aria-label="Feedback note (optional)" placeholder="What could be better? (optional)" maxLength={500}
        value={note} onChange={(event) => setNote(event.target.value)} />
      <Button type="submit" size="xs" disabled={feedback.pending}>Save note</Button>
    </form> : turn.rating === 0 && turn.note ? <span>{turn.note}</span> : null}
  </>;
}

/** Whether a message's `component` is well-formed enough to render as a system-note card:
 *  an object whose `component` kind is a non-empty string. A malformed spec (e.g. `{}`, or
 *  a non-object) returns false so the message falls back to its markdown note. The kind
 *  itself needn't be a KNOWN renderer — ChatComponent degrades an unknown/failed kind to a
 *  labelled note on its own; this only gates "card vs. plain .chat-note alert". Pure. */
function isRenderableComponent(spec: ComponentSpec | undefined): spec is ComponentSpec {
  return (
    !!spec && typeof spec === "object" && typeof spec.component === "string" && spec.component.length > 0
  );
}

/** The HITL form-response label map to render for a message (#4259), or null to fall back to
 *  the legacy text path. Only a USER message with a well-formed map holding ≥1 labelled field
 *  qualifies — so a typed turn, an older message without the map, and an empty / malformed one
 *  all keep their normal text rendering (arbitrary JSON is never treated as a form). Pure. */
function renderableFormResponse(message: ChatMessage): FormResponseDisplay | null {
  if (message.role !== "user") return null;
  const display = message.formResponse;
  if (!display || !Array.isArray(display.groups)) return null;
  const hasField = display.groups.some((group) => Array.isArray(group.fields) && group.fields.length > 0);
  return hasField ? display : null;
}

// The HITL form-response CARD (#4259): a compact, read-only key/value rendering of what the
// operator submitted to a `request_user_input` form — field titles + option labels, grouped by
// wizard step — shown in place of the raw resume JSON on the user bubble. Presentation only: the
// message's `content` still holds the byte-identical JSON the server resumed with. Reuses the DS
// Card primitive + the existing hitl-* card styling (hitl.css) — no new design-system CSS.
function FormResponseCard({ display }: { display: FormResponseDisplay }) {
  const groups = display.groups.filter((group) => Array.isArray(group.fields) && group.fields.length > 0);
  return (
    <Card className="hitl-response" data-testid="hitl-response" role="group" aria-label={display.title || "Form response"}>
      {display.title ? <div className="hitl-title hitl-response-title">{display.title}</div> : null}
      {groups.map((group, gi) => (
        <div className="hitl-response-group" key={gi}>
          {group.title ? <div className="hitl-step-title">{group.title}</div> : null}
          {group.fields.map((field, fi) => (
            <div className="hitl-field hitl-response-field" key={fi}>
              <span className="hitl-response-label">{field.label}</span>
              <div className="hitl-response-value">{field.value}</div>
            </div>
          ))}
        </div>
      ))}
    </Card>
  );
}

// Dismissed report chips (#2923): jobIds the operator ✕'d out of the transcript.
// localStorage (not sessionStorage) so a reload doesn't resurrect them — the report itself
// stays retrievable in the Background agents panel (GET /api/background); dismissal only
// affects chat rendering. Capped like the panel's seen-set (#2692).
const DISMISSED_KEY = "protoagent.chat.dismissedReports";

function dismissedSet(): Set<string> {
  try {
    return new Set(JSON.parse(readKey("local", DISMISSED_KEY) || "[]"));
  } catch {
    return new Set();
  }
}

function useDismissedReports() {
  const [dismissed, setDismissed] = useState<Set<string>>(dismissedSet);
  const dismiss = (jobId: string) => {
    // Read-merge-write so a dismiss in another tab sharing this key isn't clobbered.
    const s = dismissedSet();
    s.add(jobId);
    try {
      writeKey("local", DISMISSED_KEY, JSON.stringify([...s].slice(-300)));
    } catch {
      /* storage unavailable — the chip still hides for this page's lifetime */
    }
    setDismissed(s);
  };
  return { dismissed, dismiss };
}

// A delegation, as the operator sees it (see the early return above). A background one
// tracks its job: a spinner while it runs, ✓ / ✕ when it lands; its REPLY arrives later as
// the delegate's own message, so this row is the only placeholder in between.
function DelegationRow({ message }: { message: ChatMessage }) {
  const d = message.delegation;
  const job = useBackgroundJob(d?.background ? d.jobId : undefined);
  const state = delegationState(d, job?.status);
  const [open, setOpen] = useState(false);
  const [showWork, setShowWork] = useState(false);
  const summary = d?.summary || briefSummary(message.content);
  // Background: the job's live snapshot while it runs (the bus drops it after). Foreground:
  // the row's own, live until the delegate's final snapshot (or the turn's end) lands.
  const progress = d?.background ? (job?.status === "running" ? job.progress : undefined) : d?.progress;
  const progressLive = Boolean(progress && !progress.done);
  return (
    <Message role="assistant" className="chat-delegation">
      <div className={`chat-delegation-row chat-delegation-row--${state}`}>
        <ArrowRight size={13} aria-hidden className="chat-delegation-icon" />
        <span className="chat-delegation-target">@{message.addressedTo}</span>
        {d?.background ? <span className="chat-delegation-kind">background</span> : null}
        <span className="chat-delegation-summary" title={summary}>
          {summary}
        </span>
        {state !== "sent" ? (
          <span className="chat-delegation-status" role="img" aria-label={STATE_LABEL[state]} title={STATE_LABEL[state]}>
            {state === "running" ? <Spinner size={12} /> : state === "done" ? <Check size={13} /> : <X size={13} />}
          </span>
        ) : null}
        {progress && !progressLive && progress.toolCount > 0 ? (
          <Button variant="ghost" size="sm" aria-expanded={showWork} onClick={() => setShowWork((v) => !v)}>
            {showWork ? "Hide work" : `Show work · ${progress.toolCount}`}
          </Button>
        ) : null}
        {message.content ? (
          <Button
            variant="ghost"
            size="sm"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
          >
            {open ? "Hide brief" : "Show brief"}
          </Button>
        ) : null}
      </div>
      {d?.error ? <p className="chat-delegation-error">{d.error}</p> : null}
      {/* A coding delegate's live view (#3979): a foreground delegation's own snapshots,
          or a background one's job progress while it runs. Once a foreground run is over
          its final state stays one toggle away rather than under every finished row. */}
      {progress && (progressLive || showWork) ? <DelegateProgressView progress={progress} live={progressLive} /> : null}
      {open ? (
        <div className="chat-delegation-brief">
          <Markdown>{message.content}</Markdown>
        </div>
      ) : null}
    </Message>
  );
}

// The background-report CHIP (#2923; supersedes the ADR 0070 D4 teaser card). A finished
// job's report notification is ONE compact row — icon + title + "Open" + dismiss ✕ — the
// document viewer is the whole reading experience, so there is no excerpt/expand state in
// between. The full report is fetched BY ID (GET /api/background/{id});
// loadBackgroundReport keeps a legacy list-and-filter fallback for pre-ADR-0070 servers.
// Dismissing hides the chip from THIS transcript only (persisted per jobId); the durable
// registry (GET /api/background) keeps the report — dismissal never writes to the backend.
function BackgroundReportCard({
  message,
  report,
}: {
  message: ChatMessage;
  report: NonNullable<ChatMessage["report"]>;
}) {
  const { dismissed, dismiss } = useDismissedReports();
  if (dismissed.has(report.jobId)) return null;
  const open = () =>
    openDocument({
      title: report.title,
      subtitle: "Background agent report",
      load: () => loadBackgroundReport(report.jobId),
    });
  return (
    <Message role={message.role} className="chat-report">
      <div className="chat-report-chip">
        <FileText size={14} aria-hidden />
        <span className="chat-report-title" title={report.title}>
          {report.title}
        </span>
        <Button className="chat-report-open" size="sm" variant="ghost" onClick={open}>
          Open
        </Button>
        <Button
          variant="ghost"
          size="xs"
          icon
          onClick={() => dismiss(report.jobId)}
          title="Dismiss — hides this chip; the report itself is kept"
          aria-label="Dismiss report"
        >
          <X size={14} />
        </Button>
      </div>
    </Message>
  );
}

// Dismissed scheduled fires (#2990): keyed per FIRE (`jobId:firedAt`), not per job — a
// recurring schedule delivers many chips and dismissing one must not hide the rest.
// localStorage so a reload doesn't resurrect them; the fire's turn stays in Activity.
const DISMISSED_SCHEDULED_KEY = "protoagent.chat.dismissedScheduled";

function dismissedScheduledSet(): Set<string> {
  try {
    return new Set(JSON.parse(readKey("local", DISMISSED_SCHEDULED_KEY) || "[]"));
  } catch {
    return new Set();
  }
}

function useDismissedScheduled() {
  const [dismissed, setDismissed] = useState<Set<string>>(dismissedScheduledSet);
  const dismiss = (key: string) => {
    const s = dismissedScheduledSet();
    s.add(key);
    try {
      writeKey("local", DISMISSED_SCHEDULED_KEY, JSON.stringify([...s].slice(-300)));
    } catch {
      /* storage unavailable — the card still hides for this page's lifetime */
    }
    setDismissed(s);
  };
  return { dismissed, dismiss };
}

/** Short local time for a fire's ISO timestamp ("2:00 PM"); falls back to the raw string. */
function fmtFiredAt(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

/** Short local time for an epoch-ms timestamp ("2:00 PM"); "" when absent/invalid. */
function fmtClock(ms?: number): string {
  if (!ms) return "";
  const d = new Date(ms);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

/** A settled message's sent time for the footer widget (#3458): a concise local-time `label`
 *  plus the full, locale-aware local date-and-time (`full`) for the hover/focus tooltip. Returns
 *  `null` when `createdAt` is missing, zero, negative, non-finite, or otherwise not a real instant
 *  — so no misleading widget (and never an `Invalid Date`, throw, or current-time fallback)
 *  renders. Derives ONLY from the persisted epoch, never the render-time wall clock. Pure, so it
 *  is exercised through rendering. */
export function sentTimestamp(createdAt?: number): { label: string; full: string } | null {
  if (typeof createdAt !== "number" || !Number.isFinite(createdAt) || createdAt <= 0) return null;
  const d = new Date(createdAt);
  if (Number.isNaN(d.getTime())) return null;
  return {
    label: d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }),
    full: d.toLocaleString([], { dateStyle: "full", timeStyle: "medium" }),
  };
}

/** Collapse a result to one line — whitespace squeezed, truncated for the chip. */
function oneLine(text: string, max = 90): string {
  const flat = text.replace(/\s+/g, " ").trim();
  return flat.length > max ? `${flat.slice(0, max).trimEnd()}…` : flat;
}

// The shared result body (#2990 + #4726) for a scheduled fire — the fire time, the full
// (untruncated) summary, and the "View full result" action that opens the fire's turn in the
// document viewer. Extracted so the first-fire ScheduledReportCard and the expanded recurring
// ScheduledChip render the SAME body instead of duplicating it. Returns a fragment so each
// parent (card / chip body) owns its own flex-column wrapper + gap.
// In Home (`homeSessionId` set) the body also offers "Reply" (#5545): it quotes the report into
// Home's composer with a hidden reference to the job and fire, and focuses the composer. The
// reply is an ordinary Home message; it never resumes or steers the job's own session.
function ScheduledResultBody({
  scheduled,
  homeSessionId,
}: {
  scheduled: NonNullable<ChatMessage["scheduled"]>;
  homeSessionId?: string;
}) {
  const failed = scheduled.status === "failed";
  const title = `Scheduled task ${scheduled.jobId} ${failed ? "failed" : "ran"}`;
  const summary = scheduled.summary?.trim() || "(no output)";
  const open = () =>
    openDocument({
      title,
      subtitle: `Fired ${fmtFiredAt(scheduled.firedAt)} — full turn in Activity`,
      // The summary is the server's 500-char cut; the whole answer is the fire's own turn.
      // Falls back to the summary when that turn can't be read.
      load: () => loadFullScheduledResult(scheduled.activityContext, scheduled.taskId, summary),
    });
  return (
    <>
      <div className="chat-scheduled-summary">
        <Markdown>{summary}</Markdown>
      </div>
      <div className="chat-scheduled-actions">
        <span className="chat-scheduled-time">{fmtFiredAt(scheduled.firedAt)}</span>
        <Button size="sm" variant="ghost" onClick={open}>
          View full result
        </Button>
        {homeSessionId ? (
          <Button
            size="sm"
            variant="ghost"
            onClick={() =>
              replyToHomeEntry(homeSessionId, {
                quote: quoteEntry(title, plainPreviewText(summary)),
                context: replyContext(
                  `the result of scheduled job "${scheduled.jobId}" (${scheduled.status ?? "completed"}, fired ${scheduled.firedAt})`,
                ),
              })
            }
          >
            Reply
          </Button>
        ) : null}
      </div>
    </>
  );
}

// The scheduled-task RESULT CARD (#2990) — parallel to BackgroundReportCard, but a
// distinct visual: a calendar/clock icon (not FileText) and a full card body carrying the
// fire time, result summary, and a "View full result" link into the Activity turn (the body
// is the shared ScheduledResultBody). Rendered for the FIRST fire in a session; recurring
// re-fires collapse to ScheduledChip.
function ScheduledReportCard({
  message,
  scheduled,
  homeSessionId,
}: {
  message: ChatMessage;
  scheduled: NonNullable<ChatMessage["scheduled"]>;
  homeSessionId?: string;
}) {
  const { dismissed, dismiss } = useDismissedScheduled();
  const key = `${scheduled.jobId}:${scheduled.firedAt}`;
  if (dismissed.has(key)) return null;
  const failed = scheduled.status === "failed";
  const title = `Scheduled task ${scheduled.jobId} ${failed ? "failed" : "ran"}`;
  return (
    <Message role={message.role} className="chat-report chat-scheduled">
      <div className={`chat-scheduled-card${failed ? " chat-scheduled-card--failed" : ""}`}>
        <div className="chat-scheduled-head">
          <CalendarClock size={14} aria-hidden />
          <span className="chat-scheduled-title" title={title}>
            {title}
          </span>
          <Button
            variant="ghost"
            size="xs"
            icon
            onClick={() => dismiss(key)}
            title="Dismiss — the full turn stays in the Activity log"
            aria-label="Dismiss scheduled result"
          >
            <X size={14} />
          </Button>
        </div>
        <ScheduledResultBody scheduled={scheduled} homeSessionId={homeSessionId} />
      </div>
    </Message>
  );
}

// The compact recurring variant (#2990): a second-or-later fire of the same schedule into
// this session renders as ONE line ("Scheduled task <id> ran — <summary>") instead of a full
// card, so an hourly check can't fill the chat with 24 cards/day. But the one-liner is no
// longer a dead end (#4726): it EXPANDS in place — on click or Enter/Space, with aria-expanded
// — into the same ScheduledResultBody the first-fire card shows (summary · fire time · "View
// full result"), and collapses again on a second toggle. Expand state is LOCAL, so it is
// per-message. The dismiss ✕ is a SIBLING of the disclosure toggle (not nested), so dismissing
// never toggles the expand; it still hides the fire from this transcript in either state.
function ScheduledChip({
  message,
  scheduled,
  homeSessionId,
}: {
  message: ChatMessage;
  scheduled: NonNullable<ChatMessage["scheduled"]>;
  homeSessionId?: string;
}) {
  const { dismissed, dismiss } = useDismissedScheduled();
  const [expanded, setExpanded] = useState(false);
  const key = `${scheduled.jobId}:${scheduled.firedAt}`;
  if (dismissed.has(key)) return null;
  const failed = scheduled.status === "failed";
  const verb = failed ? "failed" : "ran";
  const line = `Scheduled task ${scheduled.jobId} ${verb} — ${oneLine(plainPreviewText(scheduled.summary || "(no output)"))}`;
  const toggle = () => setExpanded((v) => !v);
  return (
    <Message role={message.role} className="chat-report chat-scheduled-chip-msg">
      <div
        className={`chat-scheduled-chip${expanded ? " chat-scheduled-chip--open" : ""}${
          failed ? " chat-scheduled-chip--failed" : ""
        }`}
      >
        <div className="chat-scheduled-chip-row">
          <div
            role="button"
            tabIndex={0}
            className="chat-scheduled-chip-toggle"
            aria-expanded={expanded}
            onClick={toggle}
            onKeyDown={(event) => {
              if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                toggle();
              }
            }}
          >
            <CalendarClock size={14} aria-hidden />
            <span className="chat-report-title" title={line}>
              {line}
            </span>
            <ChevronDown size={14} aria-hidden className="chat-scheduled-chip-chevron" />
          </div>
          <Button
            variant="ghost"
            size="xs"
            icon
            onClick={() => dismiss(key)}
            title="Dismiss — the full turn stays in the Activity log"
            aria-label="Dismiss scheduled result"
          >
            <X size={14} />
          </Button>
        </div>
        {expanded ? (
          <div className="chat-scheduled-chip-body">
            <ScheduledResultBody scheduled={scheduled} homeSessionId={homeSessionId} />
          </div>
        ) : null}
      </div>
    </Message>
  );
}

// The server-initiated RESULT CARD — a settled scheduled fire, watch reaction, inbox/webhook
// trigger, delegated task or self-improvement review, delivered back to the chat it ran in.
// It wears the SAME raised card as a scheduled result (.chat-scheduled-card, #2990): the
// calendar/clock head, titled by trigger, COLLAPSED by default. The head is the disclosure
// toggle — click or Enter/Space, with aria-expanded, like the recurring chip — and opens in
// place to the turn's tool work plus the full markdown answer, with no truncation. Expand state
// is LOCAL, so it is per-message. The `origin` tag is persisted on the message, so a reload
// re-renders the card rather than a full-size bubble. This is a real transcript message, not an
// injected notification, so it carries no dismiss.
function ServerResultRaisedCard({
  message,
  onCancelDelegation,
  onDismissToolCall,
}: {
  message: ChatMessage;
  onCancelDelegation?: (id: string) => void;
  onDismissToolCall?: (id: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  // `origin` is always set on this path (the render branch guards it) — fall back defensively.
  const label = serverResultLabel(message.origin ?? "") ?? "Autonomous run";
  const line = `${label} — ${serverResultPreview(message.content) || "(no output)"}`;
  const time = fmtClock(message.createdAt);
  const failed = message.status === "error";
  const toggle = () => setExpanded((v) => !v);
  return (
    <Message role="assistant" className="chat-scheduled">
      <div
        className={`chat-scheduled-card${expanded ? " chat-scheduled-card--open" : ""}${
          failed ? " chat-scheduled-card--failed" : ""
        }`}
        data-origin={message.origin}
      >
        <div
          role="button"
          tabIndex={0}
          className="chat-scheduled-head chat-scheduled-chip-toggle"
          aria-expanded={expanded}
          onClick={toggle}
          onKeyDown={(event) => {
            // Only the head's own key presses toggle — not ones bubbling from a child.
            if (event.target !== event.currentTarget) return;
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              toggle();
            }
          }}
        >
          <CalendarClock size={14} aria-hidden />
          <span className="chat-scheduled-title" title={line}>
            {line}
          </span>
          {time ? <span className="chat-scheduled-time">{time}</span> : null}
          <ChevronDown size={14} aria-hidden className="chat-scheduled-chip-chevron" />
        </div>
        {/* Expanded: the FULL result with no truncation — tool cards above the answer (the resume
            payload carries the final text only, so this mirrors the history-loaded grouped layout)
            and the same markdown a normal assistant answer renders. */}
        {expanded ? (
          <div className="chat-scheduled-summary">
            {message.toolCalls && message.toolCalls.length > 0 ? (
              <ToolCalls calls={message.toolCalls} onCancelDelegation={onCancelDelegation} onDismissToolCall={onDismissToolCall} />
            ) : null}
            {message.content ? <Markdown>{message.content}</Markdown> : null}
          </div>
        ) : null}
      </div>
    </Message>
  );
}

/** Compact tokens (12340 → "12.3k", 1_200_000 → "1.2M"); raw under 1k. */
function fmtTokens(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  return `${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
}

/** Dollars: sub-cent gets 4 decimals so a fraction-of-a-cent turn still reads non-zero. */
function fmtCost(usd: number): string {
  if (usd === 0) return "$0";
  return usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

/** Turn duration, matching the tool-card style: sub-second in ms, else one-decimal seconds. */
function fmtDuration(ms: number): string {
  return ms < 1000 ? `${Math.round(ms)}ms` : `${(ms / 1000).toFixed(1)}s`;
}

/** One labelled row inside the hover tooltip. */
function TipRow({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="chat-usage-tip-row">
      <span className="chat-usage-tip-label">{label}</span>
      <span className="chat-usage-tip-value">
        {value}
        {sub ? <span className="chat-usage-tip-sub">{sub}</span> : null}
      </span>
    </div>
  );
}

/** Structured hover card: the full per-turn breakdown, honest about what each number means. */
function UsageTip({
  ctxTokens,
  threshold,
  context,
  usage,
  subscription,
  sent,
}: {
  ctxTokens?: number;
  threshold?: number;
  context?: ContextWindow;
  usage?: TurnUsage;
  subscription: boolean;
  /** The turn's sent time, when the footer folds it into this card (see UsageFooter). */
  sent?: SentStamp;
}) {
  const compaction =
    context == null
      ? null
      : context.enabled === false
        ? "off"
        : threshold
          ? `near ${threshold.toLocaleString()} tokens${context.trigger ? ` · ${context.trigger}` : ""}`
          : context.trigger
            ? `${context.trigger} · no token threshold to chart`
            : null;
  return (
    <div className="chat-usage-tip">
      {ctxTokens != null ? (
        <TipRow label="Context" value={`${ctxTokens.toLocaleString()} tokens`} sub="this turn's prompt" />
      ) : null}
      {context?.projectedTokens != null ? (
        <TipRow
          label="Next request"
          value={`~${context.projectedTokens.toLocaleString()} tokens`}
          sub="the floor the next message starts from"
        />
      ) : null}
      {compaction ? <TipRow label="Compaction" value={compaction} /> : null}
      {usage ? <TipRow label="Output" value={`${usage.outputTokens.toLocaleString()} tokens`} /> : null}
      {usage?.cacheReadTokens ? (
        <TipRow label="Cache" value={`${usage.cacheReadTokens.toLocaleString()} tokens`} sub="reused from cache" />
      ) : null}
      {usage?.durationMs ? <TipRow label="Time" value={fmtDuration(usage.durationMs)} /> : null}
      {usage?.costUsd != null ? (
        <TipRow
          label={costTipLabel(subscription)}
          value={`${costPrefix(subscription)}${fmtCost(usage.costUsd)}`}
          sub={costTipSub(subscription)}
        />
      ) : null}
      {sent ? <TipRow label="Sent" value={sent.full} /> : null}
      <p className="chat-usage-tip-note">{usageTipNote(subscription)}</p>
    </div>
  );
}

type SentStamp = { label: string; full: string };

/** The sent-time clock chip itself: `Clock` icon + concise local time, with the full local
 *  sent date-and-time as its accessible name. Focusable (`tabIndex=0`) in both modes — it is the
 *  keyboard way into whichever tooltip wraps it (its own, or the usage card's, whose
 *  `.chat-usage` trigger is not itself focusable, so the popover still has ONE tab stop). */
function SentChip({ stamp }: { stamp: SentStamp }) {
  return (
    <span className="chat-sent-time" tabIndex={0} aria-label={`Sent ${stamp.full}`}>
      <Clock size={13} aria-hidden />
      <span className="chat-sent-time-label">{stamp.label}</span>
    </span>
  );
}

/** The sent-time footer widget (#3458) — a quiet clock chip on a SETTLED assistant message
 *  (never a user bubble: the time lives only in the answer's footer), showing a concise local time with the full local sent date-and-time behind the DS
 *  `Tooltip` on pointer hover or keyboard focus. Two modes: with the usage stats OFF this
 *  standalone widget renders, with its own tooltip; with them ON the caller renders no
 *  `SentTimestamp` and instead hands the stamp to `UsageFooter`, which puts the same chip
 *  inside its trigger and a "Sent" row in its hover card — one popover, not two. The caller passes a valid `sentTimestamp` result
 *  and renders nothing when there isn't one, so a turn saved before timestamps existed (or with a
 *  zero/invalid `createdAt`) shows no widget rather than a wrong or `Invalid Date` value. The chip
 *  sits in the message's footer meta row beside the usage stats (`.chat-msg-meta`); it keeps the
 *  `Clock` icon, and the duration stat uses `Timer`, so the two never read as the same thing.
 *  Rendered only after the specialized-card early returns, so report/schedule/server-result cards
 *  keep their own timestamp treatment. */
function SentTimestamp({ stamp }: { stamp: SentStamp }) {
  return (
    <Tooltip label={stamp.full} side="top" align="start">
      <SentChip stamp={stamp} />
    </Tooltip>
  );
}

/** The per-turn footer under an assistant answer: a context-window meter (fill ⊙, with a
 *  "/ threshold" bar when compaction is token-based) · output ↓ · cost. The full breakdown is
 *  a rich hover card. Honest about scope: `contextTokens` is the live prompt size; the cost is
 *  summed across the turn's calls (see ContextWindow / TurnUsage). Given `sent` (the usage stats
 *  are on and the turn has a valid sent time), the sent-time chip rides as the LAST item in the
 *  row with no tooltip of its own, and the hover card gains a final "Sent" row — so the whole
 *  footer opens one popover. Without `sent`, the caller shows the standalone `SentTimestamp`. */
function UsageFooter({ usage, context, sent }: { usage?: TurnUsage; context?: ContextWindow; sent?: SentStamp }) {
  // Only the TRUE context-window fill (peak prompt). The old fallback to the turn's
  // summed input was the wrong axis entirely — a 38-call turn "sums" to millions while
  // the window sits at a fraction of that — so pre-context-v1 history now shows no
  // meter rather than a wrong one (#2787, ADR 0101 D6).
  const ctxTokens = context?.contextTokens;
  const threshold = context?.compactionAtTokens;
  const pct =
    ctxTokens != null && threshold ? Math.min(100, Math.round((ctxTokens / threshold) * 100)) : null;
  // Subscription-backed turns (#2463): dollars are an API-equivalent estimate, not a
  // charge — the footer and tip must say so. Cached app-wide; same key as the topbar.
  const { data: rt } = useQuery(runtimeStatusQuery());
  const subscription = isSubscriptionProvider(rt?.model?.provider);

  return (
    <Tooltip label={<UsageTip ctxTokens={ctxTokens} threshold={threshold} context={context} usage={usage} subscription={subscription} sent={sent} />} side="top" align="start">
      <div className="chat-usage">
        {ctxTokens != null ? (
          <span className="chat-usage-item" aria-label="context window">
            <Gauge size={13} aria-hidden />
            {fmtTokens(ctxTokens)}
            {threshold ? ` / ${fmtTokens(threshold)}` : ""}
            {pct != null ? (
              <span className="chat-usage-bar" aria-hidden>
                <span className="chat-usage-bar-fill" style={{ width: `${pct}%` }} data-warn={pct >= 80} />
              </span>
            ) : null}
          </span>
        ) : null}
        {usage ? (
          <span className="chat-usage-item" aria-label="output tokens">
            <ArrowDownToLine size={13} aria-hidden />
            {fmtTokens(usage.outputTokens)}
          </span>
        ) : null}
        {usage?.durationMs ? (
          <span className="chat-usage-item" aria-label="duration">
            <Timer size={13} aria-hidden />
            {fmtDuration(usage.durationMs)}
          </span>
        ) : null}
        {usage?.costUsd != null ? (
          <span className="chat-usage-item" aria-label={costAriaLabel(subscription)}>
            <Coins size={13} aria-hidden />
            {costPrefix(subscription)}
            {fmtCost(usage.costUsd)}
          </span>
        ) : null}
        {sent ? <SentChip stamp={sent} /> : null}
      </div>
    </Tooltip>
  );
}

function MessageImages({ attachments }: { attachments: ChatMessage["attachments"] }) {
  const [preview, setPreview] = useState<NonNullable<ChatMessage["attachments"]>[number] | null>(null);
  const thumbnails = validThumbnails(attachments);
  if (!thumbnails.length) return null;
  return <>
    <div className="chat-message-images">
      {thumbnails.map((attachment, index) => (
        <button key={index} type="button" aria-label={`Preview ${attachment.name}`}
          onClick={() => setPreview(attachment)}
          className="chat-message-images__button">
          <img src={attachment.thumb} alt={attachment.name}
            className="chat-message-images__thumbnail" />
        </button>
      ))}
    </div>
    {preview ? <Dialog open onClose={() => setPreview(null)} title={preview.name} width="min(640px, 96vw)">
      <img src={preview.thumb} alt={preview.name} className="chat-message-images__preview" />
    </Dialog> : null}
  </>;
}

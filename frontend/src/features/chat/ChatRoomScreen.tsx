import { useMonetization } from "@/lib/features";
import { VipName } from "@/ui/Vip";
import { usePublicLook } from "@/store/vip";
import { ChatItemsSheet } from "./ChatItemsSheet";
import { ItemVisual } from "@/features/shop/ItemVisual";
import type { DigitalItem } from "@/lib/billingApi";
import { useInventory } from "@/features/shop/useInventory";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";

import { PlayersSheet } from "@/features/chat/PlayersSheet";
import { AttachmentView } from "@/features/chat/Attachments";
import { AttachmentComposer } from "@/features/chat/AttachmentComposer";
import { ChatIcon } from "./ChatDecor";
import { ChatGameLauncher } from "./ChatGameLauncher";
import { ChatPlayCard } from "./ChatPlayCard";
import { Emoji, EmojiText } from "./Emoji";
import { StageBar, StageSky } from "@/features/game/StageBar";
import { useGame } from "@/store/game";
import { GamePanel } from "@/features/game/GamePanel";
import { ReportSheet } from "@/features/moderation/ReportSheet";
import * as api from "@/lib/chatApi";
import { clockTime, dayKey, dayLabel, faNum } from "@/lib/dates";
import { deleteMessage } from "@/lib/moderationApi";
import type { AnyMessage, Conversation } from "@/lib/types";
import { isPending } from "@/lib/types";
import { typingUserIds, useChat } from "@/store/chat";
import { useSession } from "@/store/session";
import { useInvitations } from "@/store/invitations";
import { Avatar } from "@/ui/Avatar";
import { Screen, Skeleton } from "@/ui/Screen";

const QUICK_REACTIONS = ["😂", "❤️", "😮", "👏"];

// Shared frozen defaults. A selector that returns `state.x[id] ?? []` builds a
// fresh array on every call, so the store sees a changed snapshot each render
// and re-renders forever. The fallback has to be referentially stable, and
// applying it outside the selector keeps it that way.
const NO_MESSAGES: AnyMessage[] = [];
const NO_ONLINE: number[] = [];

function lastSystemMessageId(messages: AnyMessage[]): number {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (message && message.type === "SYSTEM") return message.id;
  }
  return 0;
}

export function ChatRoomScreen() {
  const { id = "" } = useParams();
  const navigate = useNavigate();

  const me = useSession((s) => s.user);
  const look = usePublicLook(me?.vip)?.cosmetics;
  const rawMessages = useChat((s) => s.messages[id]) ?? NO_MESSAGES;
  const messages = useMemo(() => rawMessages.filter(
    (message) => !(message.type === "SYSTEM" && message.meta?.ai_error),
  ), [rawMessages]);
  const loading = useChat((s) => s.loadingHistory);
  const online = useChat((s) => s.online[id]) ?? NO_ONLINE;
  const typing = useChat((s) => s.typing[id]);
  const status = useChat((s) => s.status);
  const openConversation = useChat((s) => s.openConversation);
  const closeConversation = useChat((s) => s.closeConversation);
  const loadOlder = useChat((s) => s.loadOlder);
  const loadInvitations = useInvitations(s => s.load);

  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [showPlayers, setShowPlayers] = useState(false);
  const [showMenu, setShowMenu] = useState(false);
  const monetization = useMonetization();
  const [showItems, setShowItems] = useState(false);
  const [conversationError, setConversationError] = useState("");
  const conversationRequest = useRef(0);
  useEffect(() => { void loadInvitations().catch(() => undefined); }, [loadInvitations]);

  // Keep the room metadata and the message history as separate requests, but
  // never leave the screen looking like an empty room when metadata failed.
  // This used to swallow the error, which made the header show a generic
  // "گفتگو" and left a composer that could not actually send anything.
  const loadConversation = useCallback(async () => {
    const request = ++conversationRequest.current;
    try {
      const result = await api.getConversation(id);
      if (request !== conversationRequest.current) return;
      setConversation(result);
      setConversationError("");
    } catch (error) {
      if (request === conversationRequest.current) {
        setConversationError("گفتگو دریافت نشد؛ اتصال را بررسی کن و دوباره تلاش کن.");
      }
      throw error;
    }
  }, [id]);

  useEffect(() => {
    conversationRequest.current += 1;
    setConversation(null);
    setConversationError("");
    void openConversation(id);
    void loadConversation().catch(() => undefined);
    return () => closeConversation();
  }, [id, openConversation, closeConversation, loadConversation]);

  // Joins and departures arrive as system messages, and they change who is in
  // the room. Without this the header and the game panel keep showing the
  // participants as they were when the screen opened, so somebody who joined
  // a moment ago is rendered as "بازیکن".
  const lastSystemId = lastSystemMessageId(messages);
  useEffect(() => {
    if (!lastSystemId) return;
    void loadConversation().catch(() => undefined);
  }, [lastSystemId, loadConversation]);

  const typingIds = typingUserIds(typing, me?.id ?? 0);
  const isOwner =
    conversation?.type === "ROOM" && conversation.owner_id === me?.id;
  const isClosed = conversation?.status === "CLOSED";
  const isSystem = conversation?.is_system === true;
  const game = useGame(s => s.byConversation[id]);
  const stages = !isClosed && !isSystem && game?.session?.status === "ACTIVE" ? game.session.stages : null;

  const other = conversation?.participants.find((p) => p.id !== me?.id);
  const ai = conversation?.participants.find((p) => p.is_ai);
  const title =
    isSystem ? "سیستم" : ai ? ai.display_name : conversation && conversation.max_players > 2
      ? `جمع ${conversation.code ?? "دوستان"}`
      : (other?.display_name ?? "گفتگو");

  const subtitle =
    isSystem ? "پیام‌های سیستم" : status !== "open"
      ? "در حال اتصال…"
      : ai ? (isClosed ? "گفتگو بسته شده" : null)
      : typingIds.length > 0
        ? "در حال نوشتن…"
        : conversation && conversation.max_players > 2 ? `${faNum(online.length)} نفر آنلاین`
        : other && online.includes(other.id) ? "آنلاین" : "آفلاین";

  return (
    <Screen
      className={`chat-screen chat-room ${stages ? `staged stage-${stages.current}` : ""} ${look?.THEME ? `chat-look-${look.THEME.visual}` : ""}`}
      scroll={false}
      header={<>
        <header
          className="chat-header bar-blur flex shrink-0 flex-wrap items-center gap-1 border-b border-line-soft px-3 pb-2.5"
          style={{ paddingTop: "max(0.625rem, env(safe-area-inset-top))" }}
        >
          <button
            type="button"
            onClick={() => navigate("/chats")}
            className="press grid size-11 shrink-0 place-items-center rounded-full text-muted"
            aria-label="بازگشت"
          >
            <BackChevron />
          </button>

          {/* The whole header is the handle for the players sheet — the one
              tap that turns a finished game into a friend request. */}
          <button
            type="button"
            onClick={() => { if (isSystem) return; if (other && conversation && conversation.max_players === 2) navigate(`/people/${other.id}`); else setShowPlayers(true); }}
            disabled={isSystem}
            className="press flex min-w-0 flex-1 items-center gap-2.5 rounded-field py-1 text-start"
          >
            {isSystem ? <span className="chat-system-avatar size-[38px]"><ChatIcon name="system" /></span> : <Avatar vip={other?.vip}
              photoUrl={other?.avatar_url} avatarKey={other?.avatar || "a1"}
              name={title}
              size={38}
            />}
            <span className="min-w-0">
              <span className="block truncate text-[16px] font-bold leading-tight">
                <VipName vip={conversation?.max_players === 2 ? other?.vip : undefined}>{title}</VipName>
              </span>
              {subtitle && <span
                className={`block truncate text-[12px] leading-tight ${
                  typingIds.length > 0 || (other && online.includes(other.id)) ? "text-ok" : "text-faint"
                }`}
              >
                {subtitle}
              </span>}
            </span>
          </button>

          {!isSystem && <ChatGameLauncher key={id} conversation={conversation} selfId={me?.id ?? 0} />}
          {!isSystem && <button type="button" className="chat-header-more grid size-11 shrink-0 place-items-center rounded-full" aria-label="گزینه‌های گفتگو" aria-expanded={showMenu} onClick={() => setShowMenu(v => !v)}><ChatIcon name="more" /></button>}
          {showMenu && !isSystem && <div className="chat-room-menu flex w-full flex-wrap items-center gap-2 p-2">
          {monetization && !isClosed && <button type="button" className="min-h-11 rounded-field px-3 text-sm" onClick={() => { setShowItems(true); setShowMenu(false); }}>🎁 هدیه و استیکر</button>}
          <button type="button" className="min-h-11 rounded-field px-3 text-sm" onClick={() => { setShowPlayers(true); setShowMenu(false); }}>دیدن پروفایل بازیکن‌ها</button>
          {conversation?.code && !conversation.is_daring && !isClosed && <CopyCode code={conversation.code} />}
          {isOwner && !isClosed && (
            <CloseRoomButton
              conversationId={id}
              onClosed={(updated) => setConversation(updated)}
            />
          )}
          </div>}
        </header>
        {stages && game?.turn && <StageBar key={game.session?.id} stages={stages} conversationId={id}
          turn={game.turn} selfId={me?.id ?? 0} playing={!!me && !!game.session?.turn_order.includes(me.id)} />}
      </>}
      footer={
        isSystem ? (
          <SystemNotice />
        ) : isClosed ? (
          <ClosedNotice />
        ) : !conversation ? (
          <ConversationUnavailable error={conversationError} onRetry={() => void loadConversation()} />
        ) : (
          <>
            <GamePanel
              pairChat={conversation?.max_players === 2}
              hideStart
              conversationId={id}
              selfId={me?.id ?? 0}
              participants={conversation?.participants ?? []}
              // A private chat has two equals, so either may start a game;
              // a room belongs to whoever opened it. Until it loads, neither
              // answer is known — and the panel says so rather than guessing.
              isOwner={conversation ? conversation.type === "DIRECT" || isOwner : null}
            />
            <Composer conversationId={id} />
          </>
        )
      }
    >
      {stages && <StageSky key={stages.current} stage={stages.current} />}
      {monetization && showItems && conversation && <ChatItemsSheet key={id} conversation={conversation} onClose={() => setShowItems(false)} />}
      {conversationError && !conversation ? (
        <div className="flex h-full items-center justify-center px-6 text-center">
          <div className="max-w-sm">
            <p className="text-sm leading-7 text-bad" role="alert">{conversationError}</p>
            <button type="button" className="mt-3 min-h-11 rounded-field bg-surface-2 px-4 text-sm text-brand-soft" onClick={() => void loadConversation()}>تلاش دوباره</button>
          </div>
        </div>
      ) : <MessageList
        messages={messages}
        loading={loading}
        selfId={me?.id ?? 0}
        conversationId={id}
        onReachTop={() => void loadOlder(id)}
        groupChat={(conversation?.max_players ?? 2) > 2}
        staged={!!stages}
        playCard={isSystem ? null : <ChatPlayCard key={id} conversation={conversation} selfId={me?.id ?? 0} />}
      />}

      {showPlayers && (
        <PlayersSheet
          participants={conversation?.participants ?? []}
          selfId={me?.id ?? 0}
          onlineIds={online}
          onClose={() => setShowPlayers(false)}
        />
      )}
    </Screen>
  );
}

/** Points towards the start of the line, which in an RTL app is the right. */
function BackChevron() {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden>
      <path
        d="M9 6l6 6-6 6"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/**
 * Only the owner sees this, and only in a room.
 *
 * Closing is irreversible for everyone in the room, so it asks first —
 * a mis-tap next to the room code should not end the conversation.
 */
function CloseRoomButton({
  conversationId,
  onClosed,
}: {
  conversationId: string;
  onClosed: (conversation: Conversation) => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

  if (!confirming) {
    return (
      <button
        type="button"
        onClick={() => setConfirming(true)}
        className="press surface-raised min-h-11 shrink-0 rounded-field px-2.5 py-1.5 text-[11.5px] text-faint"
      >
        بستن
      </button>
    );
  }

  return (
    <div className="animate-fade-in flex shrink-0 gap-1">
      <button
        type="button"
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          try {
            onClosed(await api.closeRoom(conversationId));
          } finally {
            setBusy(false);
            setConfirming(false);
          }
        }}
        className="press rounded-field bg-bad px-3 py-2 text-[12px] font-bold text-white disabled:opacity-50"
      >
        ببند
      </button>
      <button
        type="button"
        onClick={() => setConfirming(false)}
        className="press rounded-field bg-surface-2 px-3 py-2 text-[12px] text-muted"
      >
        بی‌خیال
      </button>
    </div>
  );
}

function ClosedNotice() {
  return (
    <div
      className="bar-blur shrink-0 border-t border-line-soft px-6 py-4 text-center text-[13px] leading-relaxed text-muted"
      style={{ paddingBottom: "max(1rem, env(safe-area-inset-bottom))" }}
    >
      این روم بسته شده است. گفتگوها باقی می‌مانند ولی پیام جدیدی ارسال نمی‌شود.
    </div>
  );
}

function SystemNotice() {
  return (
    <div
      className="bar-blur shrink-0 border-t border-line-soft px-6 py-4 text-center text-[13px] leading-relaxed text-muted"
      style={{ paddingBottom: "max(1rem, env(safe-area-inset-bottom))" }}
    >
      این گفتگو فقط برای دریافت پیام‌های سیستم است.
    </div>
  );
}

function ConversationUnavailable({ error, onRetry }: { error: string; onRetry: () => void }) {
  return (
    <div className="bar-blur shrink-0 border-t border-line-soft px-6 py-3 text-center text-[12px] leading-relaxed text-muted">
      <span>{error || "در حال دریافت گفتگو…"}</span>
      {error && <button type="button" className="ms-2 min-h-10 rounded-field bg-surface-2 px-3 text-brand-soft" onClick={onRetry}>تلاش دوباره</button>}
    </div>
  );
}

function CopyCode({ code }: { code: string }) {
  const [copied, setCopied] = useState(false);

  return (
    <button
      type="button"
      onClick={() => {
        void navigator.clipboard?.writeText(code).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        });
      }}
      className="press surface-raised min-h-11 shrink-0 rounded-field px-2.5 py-1.5 font-mono text-[12px] tracking-[0.2em] text-muted"
      dir="ltr"
      aria-label="کپی کد روم"
    >
      {copied ? "✓" : code}
    </button>
  );
}

function MessageList({
  messages,
  loading,
  selfId,
  conversationId,
  onReachTop,
  groupChat,
  playCard,
  staged,
}: {
  messages: AnyMessage[];
  loading: boolean;
  selfId: number;
  conversationId: string;
  onReachTop: () => void;
  groupChat: boolean;
  playCard: import("react").ReactNode;
  staged: boolean;
}) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const pinnedToBottom = useRef(true);
  const previousViewportHeight = useRef(0);
  const followedTop = useRef<number | null>(null);
  const followLatest = useCallback((element: HTMLDivElement) => {
    element.scrollTop = element.scrollHeight;
    followedTop.current = element.scrollTop;
  }, []);

  useLayoutEffect(() => {
    const element = scrollRef.current;
    // Only follow new messages when the person is already at the bottom —
    // yanking them down while they read history is worse than a missed scroll.
    if (element && pinnedToBottom.current) followLatest(element);
  }, [messages.length, staged, loading, followLatest]);

  // Invitations and media may grow after the messages have loaded. Follow
  // their size only while the reader is already at the end of the chat.
  useLayoutEffect(() => {
    const element = scrollRef.current;
    const content = element?.firstElementChild;
    if (!element || !content) return;

    // A mobile keyboard changes the height of the internal scroller. If the
    // conversation previously fit in the available space, keep its top edge
    // anchored instead of letting the browser preserve a bottom offset and
    // push the first messages above the viewport. Once the list was already
    // scrollable, normal bottom-following behaviour remains unchanged.
    previousViewportHeight.current = element.clientHeight;
    const observer = new ResizeObserver(() => {
      const before = previousViewportHeight.current;
      const heightChanged = before > 0 && before !== element.clientHeight;
      const contentPreviouslyFit = element.scrollHeight <= before + 1;

      // The stage bar and turn controls may arrive after history. The latest
      // question must stay visible when that replaces the start card.
      if (!staged && heightChanged && contentPreviouslyFit) {
        element.scrollTop = 0;
      } else if (pinnedToBottom.current) {
        followLatest(element);
      }

      previousViewportHeight.current = element.clientHeight;
    });
    observer.observe(element);
    observer.observe(content);
    return () => observer.disconnect();
  }, [loading, staged, followLatest]);

  function onScroll() {
    const element = scrollRef.current;
    if (!element) return;
    // The browser can report our own scroll after the play card or footer
    // resized. That event isn't the reader scrolling up to read old messages.
    if (element.scrollTop === followedTop.current) {
      followedTop.current = null;
      return;
    }
    followedTop.current = null;
    const distanceFromBottom =
      element.scrollHeight - element.scrollTop - element.clientHeight;
    pinnedToBottom.current = distanceFromBottom < 80;
    if (element.scrollTop < 40) onReachTop();
  }

  if (loading && messages.length === 0) return <HistorySkeleton />;

  return (
    <div
      ref={scrollRef}
      onScroll={onScroll}
      className="chat-message-list h-full overflow-y-auto overscroll-contain px-3 py-4"
    >
      <div className="mx-auto flex max-w-md flex-col">
        {playCard}
        {messages.map((message, index) => {
          const previous = messages[index - 1];
          const newDay =
            !previous || dayKey(previous.created_at) !== dayKey(message.created_at);

          // Consecutive messages from one person collapse into a block: the
          // name and avatar appear once, and the gap tightens. Repeating the
          // avatar beside every line turns a conversation into a list.
          const sameAuthor =
            !newDay &&
            !!previous &&
            previous.type === message.type &&
            authorOf(previous, selfId) === authorOf(message, selfId);

          return (
            <div key={message.client_id || message.id}>
              {newDay && <DayDivider iso={message.created_at} />}
              <MessageRow
                message={message}
                selfId={selfId}
                conversationId={conversationId}
                grouped={sameAuthor}
                groupChat={groupChat}
              />
            </div>
          );
        })}
      </div>
    </div>
  );
}

function authorOf(message: AnyMessage, selfId: number): number {
  if (isPending(message)) return selfId;
  return message.sender?.id ?? 0;
}

function DayDivider({ iso }: { iso: string }) {
  return (
    <div className="chat-day-divider my-3 flex justify-center" role="separator">
      <span className="px-3 py-1 text-[11px] text-faint">
        {dayLabel(iso)}
      </span>
    </div>
  );
}

function HistorySkeleton() {
  return (
    <div className="mx-auto flex h-full max-w-md flex-col gap-4 px-3 py-6">
      {[0, 1, 2, 3].map((i) => (
        <div
          key={i}
          className={`flex gap-2 ${i % 2 ? "flex-row-reverse" : ""}`}
        >
          {i % 2 === 0 && <Skeleton className="size-8 shrink-0 rounded-full" />}
          <Skeleton
            className="h-12 rounded-card"
            // Uneven widths, because a column of identical bars reads as a
            // loading bar rather than as messages.
            {...{ style: { width: `${45 + ((i * 17) % 35)}%` } }}
          />
        </div>
      ))}
    </div>
  );
}

function SpecialReactions({ onSelect }: { onSelect: (emoji: string) => void }) {
  const { data } = useInventory();
  const emojis = [...new Set(data?.items.filter(row => row.item.kind === "REACTION").map(row => row.item.visual))];
  return <>{emojis.map(emoji => <button className="press min-h-11 px-1 text-[19px]" type="button" aria-label={`واکنش ویژه ${emoji}`} key={emoji} onClick={() => onSelect(emoji)}><Emoji value={emoji} /></button>)}</>;
}

function MessageRow({
  message,
  selfId,
  conversationId,
  grouped,
  groupChat,
}: {
  message: AnyMessage;
  selfId: number;
  conversationId: string;
  grouped: boolean;
  groupChat: boolean;
}) {
  const [showActions, setShowActions] = useState(false);
  const [showPromptFeedback, setShowPromptFeedback] = useState(false);
  const [reporting, setReporting] = useState(false);
  const toggleReaction = useChat((s) => s.toggleReaction);
  const submitPromptFeedback = useChat((s) => s.submitPromptFeedback);
  const retryMessage = useChat((s) => s.retryMessage);
  const effect = usePublicLook(message.sender?.vip)?.cosmetics?.EFFECT?.visual;

  if (message.type === "SYSTEM") {
    return (
      <p className="animate-fade-in my-2 text-center">
        <span className="rounded-full bg-surface/70 px-3 py-1 text-[11.5px] text-faint">
          {message.body}
        </span>
      </p>
    );
  }

  // Prompts are centred cards rather than bubbles: they come from the game,
  // not from a person, and they are what the next few messages are about.
  if (message.type === "GAME_PROMPT") {
    const isDare = message.meta?.choice === "DARE";
    const feedback = (message.meta?.feedback ?? {}) as {
      positive_count?: number;
      negative_count?: number;
      user_value?: "POSITIVE" | "NEGATIVE" | null;
    };
    const positiveCount = feedback.positive_count ?? 0;
    const negativeCount = feedback.negative_count ?? 0;
    return (
      // The one card in the app that is literally a card being turned over.
      <div className="chat-question-card animate-card-in my-3">
        <div
          role="button"
          tabIndex={0}
          onClick={() => setShowPromptFeedback((open) => !open)}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              setShowPromptFeedback((open) => !open);
            }
          }}
          className={`relative overflow-hidden rounded-card border p-4 text-center ${
            isDare
              ? "border-ok/30 bg-gradient-to-b from-ok/15 to-transparent"
              : "border-brand/30 bg-gradient-to-b from-brand/15 to-transparent"
          }`}
        >
          <span
            className={`mb-1.5 inline-block rounded-full px-2.5 py-0.5 text-[11px] font-extrabold ${
              isDare ? "bg-ok/20 text-ok" : "bg-brand/25 text-brand-soft"
            }`}
          >
            {message.meta.stage_title ? `${message.meta.stage_title} · ${isDare ? "جرئت" : "حقیقت"}` : message.meta.play_mode === "DEEP_TALK" ? (message.meta.category === "BOLD" ? "جسورانه 😏" : "خصوصی 🤫") : isDare ? "جرئت" : "حقیقت"}
          </span>
          <p className="text-[16px] font-semibold leading-relaxed">{message.body}</p>
          <p className="mt-2 text-[11px] text-faint">برای ثبت بازخورد روی سؤال بزن</p>
          {showPromptFeedback && (
            <div
              className="animate-rise mt-3 border-t border-line/60 pt-3"
              onClick={(event) => event.stopPropagation()}
              role="group"
              aria-label="بازخورد سؤال"
            >
              <p className="mb-2 text-[12px] font-semibold text-muted">این سؤال چطور بود؟</p>
              <div className="flex items-center justify-center gap-2">
                <button
                  type="button"
                  onClick={() => submitPromptFeedback(conversationId, message.id, "POSITIVE")}
                  className={`press rounded-full px-3 py-1.5 text-[12px] font-semibold ${feedback.user_value === "POSITIVE" ? "bg-ok/20 text-ok ring-1 ring-ok/40" : "surface-raised text-muted"}`}
                  aria-pressed={feedback.user_value === "POSITIVE"}
                >
                  👍 مناسب بود {positiveCount > 0 && <span className="ms-1 opacity-70">{faNum(positiveCount)}</span>}
                </button>
                <button
                  type="button"
                  onClick={() => submitPromptFeedback(conversationId, message.id, "NEGATIVE")}
                  className={`press rounded-full px-3 py-1.5 text-[12px] font-semibold ${feedback.user_value === "NEGATIVE" ? "bg-bad/20 text-bad ring-1 ring-bad/40" : "surface-raised text-muted"}`}
                  aria-pressed={feedback.user_value === "NEGATIVE"}
                >
                  👎 مناسب نبود {negativeCount > 0 && <span className="ms-1 opacity-70">{faNum(negativeCount)}</span>}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    );
  }

  const pending = isPending(message);
  const mine = pending || message.sender?.id === selfId;
  const failed = pending && message.failed;
  const isAnswer = message.type === "GAME_ANSWER";

  return (
    <div
      dir="ltr"
      data-mine={mine}
      className={`chat-message-row animate-rise flex gap-2 ${effect ? `message-effect-${effect}` : ""} ${grouped ? "mt-0.5" : "mt-2.5"} ${
        mine ? "justify-end" : "justify-start"
      }`}
    >
      {groupChat && !mine &&
        (grouped ? (
          <span className="w-8 shrink-0" aria-hidden />
        ) : (
          <Link to={`/people/${message.sender?.id}`} aria-label={`پروفایل ${message.sender?.display_name ?? "بازیکن"}`}>
          <Avatar vip={message.sender?.vip}
            photoUrl={message.sender?.avatar_url} avatarKey={message.sender?.avatar || "a1"}
            name={message.sender?.display_name ?? ""}
            size={32}
          />
          </Link>
        ))}

      <div dir="rtl" className={`chat-message-content flex max-w-[85%] min-w-0 flex-col ${mine ? "items-end" : "items-start"}`}>
        {groupChat && !mine && !grouped && message.sender && (
          <Link to={`/people/${message.sender.id}`} className="mb-0.5 px-1 text-[11.5px] font-semibold text-muted">
            <VipName vip={message.sender.vip}>{message.sender.display_name}</VipName>
          </Link>
        )}

        {message.attachment && !message.is_deleted && <div className="chat-attachment surface-raised w-full rounded-card p-3">
          <AttachmentView attachment={message.attachment} />
        </div>}
        {(message.body || message.is_deleted || !message.attachment) && <button
          type="button"
          onClick={() => setShowActions((open) => !open)}
          className={`chat-bubble press whitespace-pre-wrap break-words px-3.5 py-2 text-start text-[15px] leading-relaxed ${
            // The corner nearest the speaker stays tight while the rest are
            // round — the cheapest way to give a bubble a direction without
            // drawing a tail.
            mine
              ? "rounded-card rounded-se-md bg-gradient-to-b from-brand-soft to-brand text-white"
              : "rounded-card rounded-ss-md surface-raised"
          } ${grouped ? (mine ? "rounded-se-card" : "rounded-ss-card") : ""} ${
            isAnswer ? "ring-1 ring-ok/50" : ""
          } ${pending ? "opacity-60" : ""} ${failed ? "ring-1 ring-bad" : ""} ${
            message.is_deleted ? "italic opacity-50" : ""
          }`}
        >
          {message.type === "ITEM" && !message.is_deleted && message.meta.item ? <span className="chat-digital-item"><ItemVisual item={message.meta.item as DigitalItem} /><strong>{message.body}</strong><small>{(message.meta.item as DigitalItem).kind === "GIFT" ? `هدیه برای ${(message.meta.item as { recipient_name?: string }).recipient_name || "هم‌بازی"}` : ""}</small></span> : <span>{message.is_deleted ? "پیام حذف شد" : <EmojiText text={message.body} />}</span>}
          <span className="chat-bubble-time block" dir="ltr">{pending ? "در حال ارسال…" : clockTime(message.created_at)}{mine && !pending && !failed && <span className="ms-1" aria-label="ارسال شده">✓</span>}</span>
        </button>}

        {message.attachment && !message.is_deleted && <div className="chat-attachment-meta flex w-full items-center justify-between text-[10.5px] text-faint"><span>{pending ? "در حال ارسال…" : clockTime(message.created_at)}</span><button type="button" className="grid size-11 place-items-center rounded-full" aria-label="گزینه‌های پیام" aria-expanded={showActions} onClick={() => setShowActions(v => !v)}><ChatIcon name="more" /></button></div>}

        {failed && (
          <button
            type="button"
            onClick={() => retryMessage(conversationId, message.client_id)}
            className="px-1 text-[11.5px] font-semibold text-bad"
          >
            ارسال نشد — تلاش دوباره
          </button>
        )}

        {Object.keys(message.reactions).length > 0 && (
          <div className="-mt-1 flex gap-1">
            {Object.entries(message.reactions).map(([emoji, users]) => (
              <button
                key={emoji}
                type="button"
                onClick={() =>
                  !pending &&
                  toggleReaction(conversationId, message.id, emoji, users.includes(selfId))
                }
                className={`press rounded-full px-2 py-0.5 text-[11.5px] ${
                  users.includes(selfId)
                    ? "bg-brand/30 ring-1 ring-brand/40"
                    : "bg-surface-2"
                }`}
              >
                <Emoji value={emoji} /> {faNum(users.length)}
              </button>
            ))}
          </div>
        )}

        {showActions && !pending && (
          <div className="animate-rise surface-raised mt-1 flex max-w-full flex-wrap items-center gap-1 rounded-2xl px-2 py-1">
            <SpecialReactions onSelect={emoji => { toggleReaction(conversationId, message.id, emoji, (message.reactions[emoji] ?? []).includes(selfId)); setShowActions(false); }} />
            {QUICK_REACTIONS.map((emoji) => (
              <button
                key={emoji}
                type="button"
                onClick={() => {
                  toggleReaction(
                    conversationId,
                    message.id,
                    emoji,
                    (message.reactions[emoji] ?? []).includes(selfId),
                  );
                  setShowActions(false);
                }}
                className="press px-1 text-[19px]"
              >
                <Emoji value={emoji} />
              </button>
            ))}

            {/* Reporting sits next to the reactions rather than behind a long
                press: the moment someone wants it, they are already touching
                the message. */}
            <span className="mx-0.5 h-4 w-px bg-line" />
            {mine ? (
              <button
                type="button"
                onClick={() => {
                  void deleteMessage(message.id).catch(() => undefined);
                  setShowActions(false);
                }}
                className="px-1.5 text-[11.5px] text-faint"
              >
                حذف
              </button>
            ) : (
              <button
                type="button"
                onClick={() => {
                  setReporting(true);
                  setShowActions(false);
                }}
                className="px-1.5 text-[13px]"
                aria-label="گزارش پیام"
              >
                🚩
              </button>
            )}
          </div>
        )}

        {reporting && message.sender && (
          <ReportSheet
            targetUserId={message.sender.id}
            targetName={message.sender.display_name}
            messageId={message.id}
            onClose={() => setReporting(false)}
          />
        )}
      </div>
    </div>
  );
}

function Composer({ conversationId }: { conversationId: string }) {
  const [text, setText] = useState("");
  const sendMessage = useChat((s) => s.sendMessage);
  const setTyping = useChat((s) => s.setTyping);
  const typingSentAt = useRef(0);
  const areaRef = useRef<HTMLTextAreaElement>(null);

  function onChange(value: string) {
    setText(value);

    // Grow with the text up to a ceiling, so a long message is visible while
    // it is being written instead of scrolling inside one line.
    const area = areaRef.current;
    if (area) {
      area.style.height = "auto";
      area.style.height = `${Math.min(area.scrollHeight, 128)}px`;
    }

    // Throttled: the indicator only needs to be refreshed every couple of
    // seconds, and a frame per keystroke is pure noise on the channel layer.
    const now = Date.now();
    if (value && now - typingSentAt.current > 2000) {
      typingSentAt.current = now;
      setTyping(conversationId, true);
    }
  }

  function submit() {
    if (!text.trim()) return;
    sendMessage(conversationId, text);
    setText("");
    if (areaRef.current) areaRef.current.style.height = "auto";
    // Tapping the send button moves focus to the button, which closes the
    // mobile keyboard. Restore focus on the next frame so a person can keep
    // sending several messages without reopening it each time.
    requestAnimationFrame(() => areaRef.current?.focus({ preventScroll: true }));
    typingSentAt.current = 0;
    setTyping(conversationId, false);
  }

  return (
    <div
      className="chat-composer-bar bar-blur shrink-0 border-t border-line-soft px-3 py-2"
      style={{ paddingBottom: "max(0.5rem, env(safe-area-inset-bottom))" }}
    >
      <AttachmentComposer key={conversationId} conversationId={conversationId} hasText={!!text.trim()} onSendText={submit} onInsertEmoji={emoji => {
        const area = areaRef.current;
        const begin = area?.selectionStart ?? text.length;
        const end = area?.selectionEnd ?? text.length;
        onChange(text.slice(0, begin) + emoji + text.slice(end));
        requestAnimationFrame(() => { area?.focus(); area?.setSelectionRange(begin + emoji.length, begin + emoji.length); });
      }}>
        <textarea
          ref={areaRef}
          value={text}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          rows={1}
          aria-label="متن پیام"
          placeholder="پیامت رو بنویس…"
          className="max-h-32 min-h-12 min-w-0 flex-1 resize-none rounded-[1.6rem] bg-transparent py-3 ps-1 pe-4 text-[14px] outline-none placeholder:text-faint focus-visible:ring-1 focus-visible:ring-brand/60"
        />
      </AttachmentComposer>
    </div>
  );
}

import { create } from "zustand";

import { ApiError } from "@/lib/auth";
import * as api from "@/lib/chatApi";
import type { AnyMessage, Conversation, Message } from "@/lib/types";
import { isPending } from "@/lib/types";
import { useSession } from "@/store/session";
import { socket, type SocketStatus } from "@/lib/ws";

const TYPING_TTL_MS = 4000;

function newClientId(): string {
  return `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
}

function lastServerId(messages: AnyMessage[] | undefined): number {
  if (!messages) return 0;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (message && !isPending(message)) return message.id;
  }
  return 0;
}

/**
 * Merge a server message into a conversation.
 *
 * Three cases, and all three happen routinely: it replaces an optimistic bubble
 * of ours (matched by client_id), it is one we already hold (a retry or a
 * duplicate delivery), or it is new.
 */
function isActivePending(message: AnyMessage): boolean {
  // Failed optimistic messages stay pending so they can be retried, but they
  // are no longer "new" messages that should be floated to the bottom.
  return isPending(message) && !message.failed;
}

function messageTime(message: AnyMessage): number {
  const time = Date.parse(message.created_at);
  return Number.isFinite(time) ? time : 0;
}

function mergeMessage(existing: AnyMessage[], incoming: Message): AnyMessage[] {
  const byClientId = incoming.client_id
    ? existing.findIndex((m) => m.client_id === incoming.client_id)
    : -1;
  if (byClientId >= 0) {
    const next = [...existing];
    if (next[byClientId]?.is_deleted && !incoming.is_deleted) return existing;
    next[byClientId] = incoming;
    return next;
  }

  const byId = existing.findIndex((m) => !isPending(m) && m.id === incoming.id);
  if (byId >= 0) {
    if (!incoming.is_deleted) return existing;
    const next = [...existing];
    next[byId] = incoming;
    return next;
  }

  const tail = existing.at(-1);
  if (!tail || (!isPending(tail) && tail.id < incoming.id)) return [...existing, incoming];

  const next = [...existing, incoming];
  next.sort((a, b) => {
    // Only messages still being sent are floated to the end while their
    // server response is pending. A failed message is history at its original
    // time and must not jump below messages sent after it.
    const activeA = isActivePending(a);
    const activeB = isActivePending(b);
    if (activeA !== activeB) return activeA ? 1 : -1;

    const timeDifference = messageTime(a) - messageTime(b);
    if (timeDifference) return timeDifference;
    if (!isPending(a) && !isPending(b)) return a.id - b.id;
    return 0;
  });
  return next;
}

type ChatState = {
  status: SocketStatus;
  conversations: Conversation[];
  messages: Record<string, AnyMessage[]>;
  typing: Record<string, Record<number, number>>;
  online: Record<string, number[]>;
  activeId: string | null;
  loadingHistory: boolean;

  init: () => void;
  loadConversations: () => Promise<void>;
  openConversation: (id: string) => Promise<void>;
  closeConversation: () => void;
  loadOlder: (id: string) => Promise<void>;
  sendMessage: (id: string, body: string) => void;
  receiveMessage: (message: Message) => void;
  retryMessage: (id: string, clientId: string) => void;
  setTyping: (id: string, isTyping: boolean) => void;
  toggleReaction: (id: string, messageId: number, emoji: string, has: boolean) => void;
  submitPromptFeedback: (id: string, messageId: number, value: "POSITIVE" | "NEGATIVE") => void;
  markRead: (id: string) => void;
  deleteConversation: (id: string) => Promise<void>;
  totalUnread: () => number;
};

let wired = false;
let roomVersion = 0;
let recoveryVersion = 0;
let recoveryCursor: number | undefined;
let readTimer: number | undefined;
let pendingRead: { conversation_id: string; up_to_message_id: number } | undefined;
let listRequest = 0;

function flushRead() {
  window.clearTimeout(readTimer);
  readTimer = undefined;
  if (pendingRead) socket.send("chat.read", pendingRead);
  pendingRead = undefined;
}

function mergePage(existing: AnyMessage[], page: Message[]): AnyMessage[] {
  // Keep socket events that arrived during the request, including deletions.
  const seen = new Map(existing.filter(m => !isPending(m)).map(m => [m.id, m]));
  const clients = new Set(page.map(m => m.client_id).filter(Boolean));
  for (const message of page) {
    if (!seen.has(message.id) || message.is_deleted) seen.set(message.id, message);
  }
  const pending = existing.filter(m => isPending(m) && !clients.has(m.client_id));
  return [...seen.values(), ...pending].sort((a, b) => {
    if (!isPending(a) && !isPending(b)) return a.id - b.id;
    return (Number(isActivePending(a)) - Number(isActivePending(b))) || messageTime(a) - messageTime(b);
  });
}

export const useChat = create<ChatState>((set, get) => ({
  status: "idle",
  conversations: [],
  messages: {},
  typing: {},
  online: {},
  activeId: null,
  loadingHistory: false,

  init() {
    if (wired) return;
    wired = true;

    socket.onStatus((status) => set({ status }));

    socket.onEvent((type, data) => {
      switch (type) {
        case "chat.message": {
          const message = data as unknown as Message;
          const conversationId = message.conversation_id;
          if (get().activeId !== conversationId) {
            // A late acknowledgement still clears its pending bubble. Inactive
            // rooms keep no growing copy of the server's history.
            if (message.client_id && get().messages[conversationId]?.length) {
              set(state => {
                const messages = { ...state.messages };
                const rest = messages[conversationId]?.filter(m => m.client_id !== message.client_id);
                if (rest?.length) messages[conversationId] = rest;
                else delete messages[conversationId];
                return { messages };
              });
            }
            break;
          }
          set((state) => ({
            messages: {
              ...state.messages,
              [conversationId]: mergeMessage(
                state.messages[conversationId] ?? [],
                message,
              ),
            },
          }));
          // Reading a conversation you are looking at should not leave it
          // unread the moment a message lands.
          if (get().activeId === conversationId) get().markRead(conversationId);
          break;
        }

        case "conv.updated": {
          const incoming = data as unknown as Conversation;
          set((state) => {
            const existing = state.conversations.find((c) => c.id === incoming.id);
            if (data.preview_only) {
              return { conversations: state.conversations.map(c =>
                c.id === incoming.id && c.last_message_at === incoming.last_message_at
                  ? { ...c, last_message_preview: incoming.last_message_preview } : c) };
            }
            if (existing?.last_message_at && incoming.last_message_at &&
                existing.last_message_at > incoming.last_message_at) return {};
            const increment = data.sender_id !== useSession.getState().user?.id
              && incoming.last_message_at !== existing?.last_message_at;
            const merged: Conversation = {
              ...incoming,
              // The socket payload carries no participants or per-user unread;
              // keep what the list already knows rather than blanking it.
              participants: existing?.participants ?? incoming.participants,
              unread_count:
                state.activeId === incoming.id
                  ? 0
                  : (existing?.unread_count ?? 0) + Number(increment),
            };
            const rest = state.conversations.filter((c) => c.id !== incoming.id);
            return { conversations: [merged, ...rest] };
          });
          break;
        }

        case "chat.typing": {
          const { conversation_id, user_id, is_typing } = data as {
            conversation_id: string;
            user_id: number;
            is_typing: boolean;
          };
          set((state) => {
            const forConversation = { ...(state.typing[conversation_id] ?? {}) };
            if (is_typing) forConversation[user_id] = Date.now();
            else delete forConversation[user_id];
            return {
              typing: { ...state.typing, [conversation_id]: forConversation },
            };
          });
          break;
        }

        case "presence": {
          const { conversation_id, online_user_ids } = data as {
            conversation_id: string;
            online_user_ids: number[];
          };
          set((state) => ({
            online: { ...state.online, [conversation_id]: online_user_ids },
          }));
          break;
        }

        case "chat.reaction": {
          const { conversation_id, message_id, user_id, emoji, op } = data as {
            conversation_id: string;
            message_id: number;
            user_id: number;
            emoji: string;
            op: "add" | "remove";
          };
          set((state) => {
            const list = state.messages[conversation_id];
            if (!list) return {};
            return {
              messages: {
                ...state.messages,
                [conversation_id]: list.map((message) => {
                  if (isPending(message) || message.id !== message_id) return message;
                  const users = new Set(message.reactions[emoji] ?? []);
                  if (op === "add") users.add(user_id);
                  else users.delete(user_id);
                  const reactions = { ...message.reactions };
                  if (users.size) reactions[emoji] = [...users];
                  else delete reactions[emoji];
                  return { ...message, reactions };
                }),
              },
            };
          });
          break;
        }

        case "game.prompt_feedback": {
          const {
            conversation_id,
            message_id,
            positive_count,
            negative_count,
            user_value,
          } = data as {
            conversation_id: string;
            message_id: number;
            positive_count: number;
            negative_count: number;
            user_value?: "POSITIVE" | "NEGATIVE" | null;
          };
          set((state) => {
            const list = state.messages[conversation_id];
            if (!list) return {};
            return {
              messages: {
                ...state.messages,
                [conversation_id]: list.map((message) => {
                  if (isPending(message) || message.id !== message_id) return message;
                  const existing = (message.meta.feedback ?? {}) as Record<string, unknown>;
                  return {
                    ...message,
                    meta: {
                      ...message.meta,
                      feedback: {
                        ...existing,
                        positive_count,
                        negative_count,
                        // Broadcasts omit this field for other users; retain
                        // their own vote instead of clearing it.
                        user_value: user_value === undefined ? (existing.user_value ?? null) : user_value,
                      },
                    },
                  };
                }),
              },
            };
          });
          break;
        }

        case "error": {
          const { code, client_id } = data as { code: string; client_id?: string };
          if (!client_id) break;
          // Mark the optimistic bubble failed rather than dropping it, so the
          // person can see what did not send and retry it.
          set((state) => {
            const entries = Object.entries(state.messages).map(([id, list]) => [
              id,
              list.map((message) =>
                isPending(message) && message.client_id === client_id
                  ? { ...message, failed: true, meta: { ...message.meta, error: code } }
                  : message,
              ),
            ]);
            return { messages: Object.fromEntries(entries) as ChatState["messages"] };
          });
          break;
        }
      }
    });

    socket.onResume(() => {
      void get().loadConversations().catch(() => undefined);
      const id = get().activeId;
      if (!id) return;
      const version = ++recoveryVersion;
      // The cursor belongs to this backfill, not to a concurrent live frame.
      recoveryCursor ??= lastServerId(get().messages[id]);
      const recover = async () => {
        while (version === recoveryVersion && get().activeId === id) {
          const after = recoveryCursor ?? 0;
          let page: Message[];
          try {
            page = await api.fetchMessages(id, { after, limit: 100 });
          } catch (error) {
            if (version !== recoveryVersion) return;
            if (error instanceof ApiError && [400, 401, 403, 404, 410].includes(error.status)) {
              recoveryCursor = undefined;
              return;
            }
            window.setTimeout(() => void recover(), 5000 + Math.random() * 2000);
            return;
          }
          if (version !== recoveryVersion || get().activeId !== id) return;
          if (page.length) {
            set(state => ({ messages: { ...state.messages,
              [id]: mergePage(state.messages[id] ?? [], page),
            }}));
          }
          const last = page.at(-1)?.id ?? after;
          if (page.length < 100 || last <= after) {
            recoveryCursor = undefined;
            get().markRead(id);
            return;
          }
          recoveryCursor = last;
        }
      };
      void recover();
    });

    socket.connect();
  },

  async loadConversations() {
    const request = ++listRequest;
    const before = new Map(get().conversations.map(c => [c.id, c]));
    const conversations = await api.listConversations();
    if (request !== listRequest) return;
    set(state => {
      const changed = state.conversations.filter(c => before.get(c.id) !== c);
      const updates = new Map(changed.map(c => [c.id, c]));
      const present = new Set(conversations.map(c => c.id));
      return { conversations: [
        ...changed.filter(c => !present.has(c.id) && !before.has(c.id)),
        ...conversations.map(c => {
          const newer = updates.get(c.id);
          return newer?.last_message_at && newer.last_message_at >= (c.last_message_at ?? "")
            ? { ...newer, participants: c.participants } : c;
        }),
      ] };
    });
  },

  async openConversation(id) {
    const version = ++roomVersion;
    ++recoveryVersion;
    recoveryCursor = undefined;
    set(state => ({ activeId: id, loadingHistory: true,
      messages: { ...state.messages, [id]: (state.messages[id] ?? []).filter(isPending) },
    }));
    socket.subscribe(id);
    try {
      const history = await api.fetchMessages(id, { limit: 50 });
      if (version !== roomVersion) return;
      set((state) => ({
        messages: { ...state.messages, [id]: mergePage(state.messages[id] ?? [], history) },
        loadingHistory: false,
      }));
      get().markRead(id);
    } catch {
      if (version === roomVersion) set({ loadingHistory: false });
    }
  },

  closeConversation() {
    const id = get().activeId;
    ++roomVersion;
    ++recoveryVersion;
    flushRead();
    if (id) socket.unsubscribe(id);
    set(state => {
      const messages = { ...state.messages };
      const online = { ...state.online };
      const typing = { ...state.typing };
      if (id) {
        const pending = messages[id]?.filter(isPending);
        if (pending?.length) messages[id] = pending;
        else delete messages[id];
        delete online[id];
        delete typing[id];
      }
      return { activeId: null, loadingHistory: false, messages, typing, online };
    });
  },

  async loadOlder(id) {
    const list = get().messages[id] ?? [];
    const first = list.find((message) => !isPending(message));
    if (!first || isPending(first)) return;

    const version = roomVersion;
    const older = await api.fetchMessages(id, { before: first.id, limit: 50 });
    if (version !== roomVersion || !older.length) return;
    set((state) => ({
      messages: { ...state.messages, [id]: mergePage(state.messages[id] ?? [], older) },
    }));
  },

  sendMessage(id, body) {
    const text = body.trim();
    if (!text) return;

    const clientId = newClientId();
    const optimistic: AnyMessage = {
      id: -Date.now(),
      conversation_id: id,
      type: "TEXT",
      body: text,
      sender: null,
      reply_to_id: null,
      client_id: clientId,
      meta: {},
      created_at: new Date().toISOString(),
      is_deleted: false,
      reactions: {},
      pending: true,
    };

    set((state) => ({
      messages: { ...state.messages, [id]: [...(state.messages[id] ?? []), optimistic] },
    }));

    socket.send("chat.send", {
      conversation_id: id,
      client_id: clientId,
      body: text,
    });
  },

  receiveMessage(message) {
    if (get().activeId === message.conversation_id) set((state) => ({ messages: {
      ...state.messages,
      [message.conversation_id]: mergeMessage(state.messages[message.conversation_id] ?? [], message),
    } }));
    if (get().activeId === message.conversation_id) get().markRead(message.conversation_id);
    void get().loadConversations().catch(() => undefined);
  },

  retryMessage(id, clientId) {
    const message = (get().messages[id] ?? []).find((m) => m.client_id === clientId);
    if (!message) return;
    set((state) => ({
      messages: {
        ...state.messages,
        [id]: (state.messages[id] ?? []).map((m) =>
          m.client_id === clientId ? { ...m, failed: false } : m,
        ),
      },
    }));
    // Same client_id: if the original did reach the server, this is recognised
    // as a duplicate instead of posting the message twice.
    socket.send("chat.send", {
      conversation_id: id,
      client_id: clientId,
      body: message.body,
    });
  },

  setTyping(id, isTyping) {
    socket.send("chat.typing", { conversation_id: id, is_typing: isTyping });
  },

  toggleReaction(id, messageId, emoji, has) {
    socket.send("chat.react", {
      conversation_id: id,
      message_id: messageId,
      emoji,
      op: has ? "remove" : "add",
    });
  },

  submitPromptFeedback(id, messageId, value) {
    socket.send("game.prompt_feedback", {
      conversation_id: id,
      message_id: messageId,
      value,
    });
  },

  markRead(id) {
    const upTo = lastServerId(get().messages[id]);
    if (!upTo) return;
    if (recoveryCursor !== undefined) return;
    if (pendingRead && pendingRead.conversation_id !== id) flushRead();
    pendingRead = { conversation_id: id, up_to_message_id: upTo };
    readTimer ??= window.setTimeout(flushRead, 1000);
    if (!get().conversations.some(c => c.id === id && c.unread_count)) return;
    set((state) => ({
      conversations: state.conversations.map((c) =>
        c.id === id ? { ...c, unread_count: 0 } : c,
      ),
    }));
  },

  async deleteConversation(id) {
    await api.deleteConversation(id);
    ++listRequest;
    set((state) => ({
      conversations: state.conversations.filter((c) => c.id !== id),
      messages: Object.fromEntries(
        Object.entries(state.messages).filter(([key]) => key !== id),
      ),
      activeId: state.activeId === id ? null : state.activeId,
    }));
  },

  totalUnread() {
    return get().conversations.reduce((sum, c) => sum + c.unread_count, 0);
  },
}));

export const typingUserIds = (
  typing: Record<number, number> | undefined,
  selfId: number,
): number[] => {
  if (!typing) return [];
  const cutoff = Date.now() - TYPING_TTL_MS;
  return Object.entries(typing)
    .filter(([userId, at]) => at > cutoff && Number(userId) !== selfId)
    .map(([userId]) => Number(userId));
};

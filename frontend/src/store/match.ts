import { create } from "zustand";

import * as api from "@/lib/matchApi";
import type { AISettings, MatchMode, MatchTicket, Person } from "@/lib/types";
import { socket } from "@/lib/ws";

type MatchStore = {
  aiSettings: AISettings | null;
  modes: MatchMode[];
  onlineCount: number;
  activePeople: Person[];
  loaded: boolean;
  lobbyError: boolean;
  ticket: MatchTicket | null;
  /** Set when a match lands; the screen navigates and clears it. */
  matchedConversationId: string | null;
  expired: { suggestedMode: string } | null;
  error: string | null;

  init: () => void;
  loadLobby: () => Promise<void>;
  loadModes: () => Promise<void>;
  resume: () => Promise<void>;
  enqueue: (mode: string, aiConsent?: boolean, useCredit?: boolean, allowFallback?: boolean) => Promise<void>;
  cancel: () => Promise<void>;
  clearMatch: () => void;
  dismissExpired: () => void;
};

let wired = false;
let matchVersion = 0;
let lobbyRequest: Promise<void> | undefined;
const PENDING_SEARCH_KEY = "ft.pending-search";
let pendingSearchId: number | undefined;
function rememberSearch(id: number | null) {
  pendingSearchId = id ?? undefined;
  try {
    if (id === null) sessionStorage.removeItem(PENDING_SEARCH_KEY);
    else sessionStorage.setItem(PENDING_SEARCH_KEY, String(id));
  } catch { /* Private browsers may disable storage; recovery still works in memory. */ }
}
function rememberedSearch(): number | undefined {
  try {
    const id = Number(sessionStorage.getItem(PENDING_SEARCH_KEY));
    return Number.isSafeInteger(id) && id > 0 ? id : undefined;
  } catch { return pendingSearchId; }
}

export const useMatch = create<MatchStore>((set, get) => ({
  aiSettings: null,
  modes: [],
  onlineCount: 0,
  activePeople: [],
  loaded: false,
  lobbyError: false,
  ticket: null,
  matchedConversationId: null,
  expired: null,
  error: null,

  init() {
    if (wired) return;
    wired = true;

    socket.onEvent((type, data) => {
      switch (type) {
        case "billing.changed":
          void get().loadModes().catch(() => undefined);
          break;
        case "mm.queued":
        case "mm.searching":
          if (type === "mm.searching" && get().ticket?.id !== Number(data.id)) break;
          rememberSearch(Number(data.id));
          set({ ticket: data as unknown as MatchTicket, expired: null });
          break;

        case "mm.matched":
          matchVersion += 1;
          rememberSearch(null);
          set({
            ticket: null,
            matchedConversationId: String(data.conversation_id),
          });
          break;

        case "mm.expired":
          if (get().ticket && get().ticket?.id !== Number(data.id)) break;
          void get().loadModes().catch(() => undefined);
          matchVersion += 1;
          rememberSearch(null);
          set({
            ticket: null,
            expired: { suggestedMode: String(data.suggested_mode ?? "group") },
          });
          break;

        case "mm.cancelled":
          void get().loadModes().catch(() => undefined);
          matchVersion += 1;
          rememberSearch(null);
          set({ ticket: null });
          break;
      }
    });

    // A reconnect must not strand someone on a waiting screen for a queue they
    // are no longer in — or drop them off one they still are. The lobby's
    // queue health and presence row are stale by then too.
    socket.onResume(() => {
      void get().resume().catch(() => undefined);
      void get().loadLobby().catch(() => undefined);
    });
  },

  loadLobby() {
    lobbyRequest ??= api.getLobby().then(lobby => {
      set({
        modes: lobby.modes,
        aiSettings: lobby.ai_settings ?? null,
        onlineCount: lobby.online_count,
        activePeople: lobby.active_people,
        loaded: true,
        lobbyError: false,
      });
    }).catch(error => {
      set({ lobbyError: true });
      throw error;
    }).finally(() => { lobbyRequest = undefined; });
    return lobbyRequest;
  },

  async loadModes() {
    set({ modes: await api.listModes(), loaded: true });
  },

  async resume() {
    const version = matchVersion;
    const status = await api.getMatchStatus(get().ticket?.id ?? rememberedSearch());
    if (version !== matchVersion) return;
    if ("id" in status && status.state === "MATCHED" && status.conversation_id) {
      matchVersion += 1;
      rememberSearch(null);
      set({ ticket: null, matchedConversationId: status.conversation_id });
    } else if ("id" in status && status.state === "QUEUED") {
      rememberSearch(status.id);
      set({ ticket: status });
    } else {
      rememberSearch(null);
      set({ ticket: null });
    }
  },

  async enqueue(mode, aiConsent = false, useCredit = false, allowFallback = false) {
    set({ error: null, expired: null });
    const startedVersion = ++matchVersion;
    const ticket = await api.enqueue(mode, aiConsent, useCredit, allowFallback);
    if (ticket.state === "MATCHED" && ticket.conversation_id) {
      rememberSearch(null);
      set({ ticket: null, matchedConversationId: ticket.conversation_id });
    } else if (startedVersion === matchVersion) {
      rememberSearch(ticket.state === "QUEUED" ? ticket.id : null);
      set({ ticket: ticket.state === "QUEUED" ? ticket : null });
    }
    void get().loadLobby().catch(() => undefined);
  },

  async cancel() {
    matchVersion += 1;
    const result = await api.cancelMatch(get().ticket?.id ?? rememberedSearch());
    rememberSearch(null);
    set({ ticket: null, ...(result?.state === "MATCHED" && result.conversation_id ? { matchedConversationId: result.conversation_id } : {}) });
    void get().loadLobby().catch(() => undefined);
  },

  clearMatch() {
    set({ matchedConversationId: null });
  },

  dismissExpired() {
    set({ expired: null });
  },
}));

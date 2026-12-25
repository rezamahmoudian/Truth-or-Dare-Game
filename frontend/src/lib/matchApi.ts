import { authFetch } from "@/lib/auth";
import type { Lobby, MatchMode, MatchTicket } from "@/lib/types";

/** Everything the home screen needs, in one request. */
export const getLobby = () => authFetch<Lobby>("/lobby/");

export const listModes = () => authFetch<MatchMode[]>("/match-modes/");

export const getMatchStatus = (ticketId?: number) =>
  authFetch<MatchTicket | { state: "IDLE" }>(ticketId ? `/match/?ticket_id=${ticketId}` : "/match/");

export const enqueue = (mode: string, aiConsent = false, useCredit = false, allowFallback = false) =>
  authFetch<MatchTicket>("/match/", {
    method: "POST",
    body: JSON.stringify({ mode, ai_consent: aiConsent, use_credit: useCredit, allow_ai_fallback: allowFallback }),
  });

export const cancelMatch = (ticketId?: number) => authFetch<MatchTicket | null>(ticketId ? `/match/?ticket_id=${ticketId}` : "/match/", { method: "DELETE" });

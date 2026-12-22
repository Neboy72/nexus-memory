/**
 * Test-Helfer für die Turn-Autorisierung ab 0.22.101.
 *
 * Ein Direktchat mit frischer, sendergebundener Owner-Beobachtung ist die
 * einzige Lage, in der cfg.accessLevel über "public" hinaus wirken darf.
 * Tests, die nur die Werkzeug-Logik prüfen (nicht die Autorisierung selbst),
 * stellen diese Lage hiermit explizit her:
 *   - Raum-Beobachtung: observeAuthor(roomKey, ownerId, false, [ownerId], now)
 *   - TurnMarker: ownerVerified=true, shared=false, Plattform/Account/Sender
 *   - Tool-Bindung: gleiche Identität wie der Marker
 */
import { bindToolSession, resetTurnContext, setTurnContext } from "./lib/turn-context.ts"
import { observeAuthor, resetRoomState } from "./lib/room-state.ts"

export const TEST_CHANNEL = "telegram"
export const TEST_ACCOUNT = ""
export const TEST_OWNER = "owner-1"

export function resetTurnAuth() {
  resetTurnContext()
  resetRoomState()
}

export function roomKeyFor(channelId = TEST_CHANNEL, accountId = TEST_ACCOUNT, chatId = "test") {
  const prefix = accountId ? `${channelId}@${encodeURIComponent(accountId)}` : channelId
  return `${prefix}:chat:${chatId}`
}

/**
 * Setzt eine frische Owner-Beobachtung, einen privaten TurnMarker und bindet
 * den Werkzeugaufruf mit passender Identität. Gibt den Marker zurück.
 */
export function grantPrivateTurn(session, callId, opts = {}) {
  const now = opts.now ?? Date.now()
  const channelId = opts.channelId ?? TEST_CHANNEL
  const accountId = opts.accountId ?? TEST_ACCOUNT
  const senderId = opts.senderId ?? TEST_OWNER
  const owners = opts.owners ?? [senderId]
  const roomKey = opts.roomKey ?? roomKeyFor(channelId, accountId, opts.chatId ?? "test")
  const isGroup = opts.isGroup ?? false
  const approved = opts.approved ?? false
  observeAuthor(roomKey, senderId, false, owners, now)
  setTurnContext({
    isGroup,
    sessionKey: session,
    at: opts.markerAt ?? now,
    shared: false,
    approved,
    ownerVerified: true,
    roomKey,
    channelId,
    accountId,
    senderId,
  })
  if (callId !== undefined) {
    bindToolSession(callId, session, { channelId, accountId, senderId }, opts.bindAt ?? now)
  }
  return { channelId, accountId, senderId, roomKey, now }
}

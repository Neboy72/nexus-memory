/**
 * Dienstneustart mitten im Betrieb (29.11.2026).
 *
 *   node test-recall-reconnect.mjs
 *
 * Befund: Seit dem Neustart des Dienstes am 28.11. 23:31 kam kein Merkblock
 * mehr. Die alte `mcp-session-id` gilt nach dem Neustart nicht mehr; der
 * Abruf lieferte still nichts, und es gab keine Zeile, die das zeigte.
 *
 * Hier wird geprueft:
 *   1. Nach einem Neustart (Sitzung ungueltig) verhandelt das Plugin neu und
 *      liefert wieder Eintraege.
 *   2. Ein Abruf mit null Treffern schreibt eine Zeile mit Grund.
 *   3. Ein nicht erreichbarer Dienst schreibt eine Zeile mit Grund.
 */
import assert from 'node:assert/strict'
import { appendFileSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { apply } from './index.js'

const INSTALL_KEY = 'install-key'
const DATUM = new Date().toISOString().slice(0, 10)

function jsonResponse(payload, headers = {}, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  })
}

function humanMessage(text) {
  return { role: 'user', content: [{ type: 'text', text }], source: { kind: 'user' } }
}

function treffer() {
  return {
    id: 'p1',
    text: 'Nexus Memory sichert jede Nacht um zwei Uhr auf die Synology.',
    score: 0.9, category: 'fact', source: 'paperless',
    created_at: '2026-11-01T00:00:00Z', access_level: 'private', verification: 'unchecked',
  }
}

async function mitPlugin(run, { leer = false, kaputt = false, rpcFehler = null } = {}) {
  const dataDir = mkdtempSync(path.join(os.tmpdir(), 'dsh-reconnect-'))
  writeFileSync(path.join(dataDir, 'service_auth.key'), INSTALL_KEY, { mode: 0o600 })
  const logPfad = path.join(dataDir, 'logs', `dsh-recall-${DATUM}.jsonl`)
  const originalFetch = globalThis.fetch
  const originalData = process.env.NEXUS_DATA_DIR
  process.env.NEXUS_DATA_DIR = dataDir

  const zustand = { gueltig: new Set(), init: 0, recall: 0, rpcFehler: 0 }
  const handlers = new Map()

  globalThis.fetch = async (url, init = {}) => {
    const ziel = String(url)
    const body = init.body ? JSON.parse(init.body) : undefined
    if (kaputt) throw new TypeError('fetch failed')
    if (ziel.endsWith('/healthz')) return jsonResponse({ status: 'ok' })
    if (ziel.endsWith('/enroll')) return jsonResponse({ key: 'agent-key' })
    if (!ziel.endsWith('/mcp')) return jsonResponse({ ok: true })
    const method = body?.method
    if (method === 'initialize') {
      zustand.init += 1
      const sid = 'sitzung-' + String(zustand.init)
      zustand.gueltig.add(sid)
      return jsonResponse({ jsonrpc: '2.0', id: body.id,
        result: { protocolVersion: '2024-11-05', serverInfo: { version: '0.22.82' } } },
        { 'mcp-session-id': sid })
    }
    const sid = init.headers?.['mcp-session-id']
    if (!zustand.gueltig.has(sid)) {
      // Genau das antwortet der Dienst nach einem Neustart auf die alte Sitzung.
      return jsonResponse({ error: 'Session not found' }, {}, 404)
    }
    if (method === 'tools/call') {
      // Der zweite Weg einer abgelaufenen Sitzung: HTTP 200, aber der Fehler
      // steht im JSON-RPC-Umschlag. `einmalig` bildet den Dienst ab, der nach
      // der neuen Verhandlung wieder antwortet; ohne `einmalig` bleibt der
      // Fehler stehen.
      if (rpcFehler && (!rpcFehler.einmalig || zustand.rpcFehler === 0)) {
        zustand.rpcFehler += 1
        const { code, message } = rpcFehler
        return jsonResponse({ jsonrpc: '2.0', id: body.id, error: { code, message } })
      }
      zustand.recall += 1
      const results = leer ? [] : [treffer()]
      return jsonResponse({ jsonrpc: '2.0', id: body.id,
        result: { content: [{ type: 'text', text: JSON.stringify({ results }) }] } })
    }
    return jsonResponse({ jsonrpc: '2.0', id: body.id, result: {} })
  }

  const ctx = {
    logger: { warn() {}, info() {}, debug() {} },
    effect() {},
    on(event, handler) { handlers.set(event, handler) },
  }
  try {
    apply(ctx, { transport: 'http', dataDir,
      keyFile: path.join(dataDir, 'service_auth.key'), baseUrl: 'http://stub', recallMinChars: 5, recallMinWords: 1 })
    const handler = handlers.get('agent/pre-step')
    assert.equal(typeof handler, 'function', 'agent/pre-step registriert')
    await run({
      zustand,
      zeilen: () => existsSync(logPfad)
        ? readFileSync(logPfad, 'utf8').trim().split('\n').filter(Boolean).map((l) => JSON.parse(l))
        : [],
      schritt: async (text) => {
        const messages = [humanMessage(text)]
        return handler({ step: 1, messages, signal: new AbortController().signal },
          async () => ({ messages }))
      },
    })
  } finally {
    globalThis.fetch = originalFetch
    if (originalData === undefined) delete process.env.NEXUS_DATA_DIR
    else process.env.NEXUS_DATA_DIR = originalData
    rmSync(dataDir, { recursive: true, force: true })
  }
}

const faelle = []
const fall = (titel, fn, optionen) => faelle.push([titel, fn, optionen])

fall('Neustart: ungueltige Sitzung -> neu verhandeln und wieder Eintraege', async (h) => {
  const eins = await h.schritt('Wie sichere ich Nexus Memory auf die Synology?')
  assert.equal(eins.messages.length, 2, 'beim ersten Abruf kommt der Block')
  assert.equal(h.zustand.init, 1)

  h.zustand.gueltig.clear()          // der Dienst wurde neu gestartet
  const zwei = await h.schritt('Wie sichere ich Nexus Memory auf die Synology?')
  assert.equal(zwei.messages.length, 2, 'nach dem Neustart muss der Block wieder kommen')
  assert.equal(h.zustand.init, 2, 'das Plugin muss sich neu verhandeln (initialize)')
  // zwei erreichte tools/call: der erste (vor dem Neustart) und der nach der
  // neuen Verhandlung; der 404-Versuch zaehlt im Stub nicht als Abruf.
  assert.equal(h.zustand.recall, 2, 'der Abruf wird nach dem Neustart wiederholt')

  const zeilen = h.zeilen()
  assert.equal(zeilen.length, 2, zeilen)
  assert.equal(zeilen[0].grund, 'eingespielt')
  assert.equal(zeilen[1].grund, 'eingespielt')
  assert.ok(zeilen[0].entries > 0)
})

fall('Sitzungsfehler als JSON-RPC-Fehler (HTTP 200) -> neu verhandeln und wiederholen', async (h) => {
  const decision = await h.schritt('Wie sichere ich Nexus Memory auf die Synology?')
  assert.equal(decision.messages.length, 2, 'nach der neuen Verhandlung kommt der Block')
  assert.equal(h.zustand.rpcFehler, 1, 'der Stub antwortet genau einmal mit dem Sitzungsfehler')
  assert.equal(h.zustand.init, 2, 'das Plugin muss sich neu verhandeln (initialize)')
  assert.equal(h.zustand.recall, 1, 'der Aufruf wird genau einmal erfolgreich wiederholt')
  const zeilen = h.zeilen()
  assert.equal(zeilen.length, 1, zeilen)
  assert.equal(zeilen[0].grund, 'eingespielt')
  assert.ok(zeilen[0].entries > 0)
}, { rpcFehler: { code: -32001, message: 'Session not found', einmalig: true } })

fall('Fehler ohne Sitzungsbezug als JSON-RPC-Fehler -> keine neue Verhandlung', async (h) => {
  const decision = await h.schritt('Wie sichere ich Nexus Memory auf die Synology?')
  assert.equal(decision.messages.length, 1, 'ohne Ergebnis kommt kein Block')
  assert.equal(h.zustand.rpcFehler, 1, 'der Stub antwortet mit dem Fehler')
  assert.equal(h.zustand.init, 1, 'der Fehler ist nicht sitzungsbezogen: kein initialize')
  assert.equal(h.zustand.recall, 0, 'kein erfolgreicher Abruf')
  const zeilen = h.zeilen()
  assert.equal(zeilen.length, 1, zeilen)
  assert.equal(zeilen[0].grund, 'Fehler')
  assert.match(zeilen[0].fehler, /invalid params/)
}, { rpcFehler: { code: -32602, message: 'invalid params' } })

fall('leerer Abruf schreibt eine Zeile mit Grund', async (h) => {
  const decision = await h.schritt('Wie sichere ich Nexus Memory auf die Synology?')
  assert.equal(decision.messages.length, 1, 'ohne Treffer kommt kein Block')
  const zeilen = h.zeilen()
  assert.equal(zeilen.length, 1, 'auch ein leerer Abruf muss eine Zeile schreiben')
  assert.equal(zeilen[0].entries, 0)
  assert.equal(zeilen[0].grund, 'kein Treffer')
  assert.ok(zeilen[0].ts, 'Zeitstempel fehlt')
}, { leer: true })

fall('nicht erreichbarer Dienst schreibt eine Zeile mit Grund', async (h) => {
  const decision = await h.schritt('Wie sichere ich Nexus Memory auf die Synology?')
  assert.equal(decision.messages.length, 1)
  const zeilen = h.zeilen()
  assert.equal(zeilen.length, 1, zeilen)
  assert.ok(['Dienst nicht erreichbar', 'Fehler', 'Zeitueberschreitung'].includes(zeilen[0].grund),
    zeilen[0].grund)
  assert.ok(zeilen[0].fehler, 'der Fehlertext gehoert in die Zeile')
}, { kaputt: true })

let fehlgeschlagen = 0
for (const [titel, fn, optionen] of faelle) {
  try {
    await mitPlugin(fn, optionen)
    console.log('ok   ' + titel)
  } catch (error) {
    fehlgeschlagen += 1
    console.log('FAIL ' + titel)
    console.log('     ' + String(error?.message ?? error).split('\n').slice(0, 6).join('\n     '))
  }
}
console.log(`\n${faelle.length - fehlgeschlagen}/${faelle.length} bestanden`)
process.exit(fehlgeschlagen === 0 ? 0 : 1)

/**
 * Selbstmeldung des DSH-Plugins (05.12.2026).
 *
 *   node test-self-check.mjs
 *
 * Befund: DS-Bot war der einzige Kanal ohne `agent-selfcheck-*.json`. Die
 * server-seitige Wache konnte ihn deshalb nicht sehen; fiel sein Gedaechtnis
 * aus, blieb es still.
 *
 * Geprueft wird der Dateivertrag ({agent_id, ok, reason, fix, interpreter,
 * plugin_version, ts}), der Warntext, die Namenssanierung und dass ein nicht
 * beschreibbarer Zielordner NICHT wirft.
 */
import assert from 'node:assert/strict'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { buildSelfCheckWarning, resetSelfCheckForTest, writeSelfCheck } from './self-check.js'

const FELDER = ['agent_id', 'fix', 'interpreter', 'ok', 'plugin_version', 'reason', 'ts']

/** Setzt NEXUS_DATA_DIR/AGENT_ID fuer einen Fall und raeumt danach auf. */
function mitDaten(fn, agentId = 'ds-bot') {
  const dir = mkdtempSync(path.join(os.tmpdir(), 'dsh-selfcheck-'))
  const alt = { daten: process.env.NEXUS_DATA_DIR, agent: process.env.NEXUS_AGENT_ID }
  process.env.NEXUS_DATA_DIR = dir
  if (agentId === undefined) delete process.env.NEXUS_AGENT_ID
  else process.env.NEXUS_AGENT_ID = agentId
  resetSelfCheckForTest()
  try {
    return fn(dir)
  } finally {
    if (alt.daten === undefined) delete process.env.NEXUS_DATA_DIR
    else process.env.NEXUS_DATA_DIR = alt.daten
    if (alt.agent === undefined) delete process.env.NEXUS_AGENT_ID
    else process.env.NEXUS_AGENT_ID = alt.agent
    resetSelfCheckForTest()
    rmSync(dir, { recursive: true, force: true })
  }
}

function datei(dir) {
  return path.join(dir, 'agent-selfcheck-ds-bot.json')
}

const faelle = []
const fall = (titel, fn) => faelle.push([titel, fn])

fall('ok=true schreibt die Datei mit allen Feldern', () => mitDaten((dir) => {
  const fix = 'start the nexus-memory service (127.0.0.1:9122) and check http://127.0.0.1:9122/healthz'
  writeSelfCheck(true, '', fix)

  assert.ok(existsSync(datei(dir)), 'Datei fehlt: ' + datei(dir))
  const payload = JSON.parse(readFileSync(datei(dir), 'utf8'))

  assert.deepEqual(Object.keys(payload).sort(), FELDER, 'Feldsatz weicht vom Vertrag ab')
  assert.equal(payload.agent_id, 'ds-bot')
  assert.equal(payload.ok, true)
  assert.equal(payload.reason, '')
  assert.equal(payload.fix, fix)
  assert.equal(payload.interpreter, process.execPath)
  assert.match(payload.ts, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/, payload.ts)

  const paket = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8'))
  assert.equal(payload.plugin_version, paket.version, 'Plugin-Version fehlt/falsch')
}))

fall('ok=false schreibt Grund und erzeugt den Warntext', () => mitDaten((dir) => {
  const grund = 'Dienst nicht erreichbar: fetch failed'
  const fix = 'start the nexus-memory service (127.0.0.1:9122)'
  writeSelfCheck(false, grund, fix)

  const payload = JSON.parse(readFileSync(datei(dir), 'utf8'))
  assert.equal(payload.ok, false)
  assert.equal(payload.reason, grund)
  assert.equal(payload.fix, fix)

  const warnung = buildSelfCheckWarning()
  assert.equal(warnung.length, 5, warnung.join('\n'))
  assert.equal(warnung[0], '## Nexus Memory self-check: NOT WORKING')
  assert.match(warnung[1], /Cause: Dienst nicht erreichbar/)
  assert.match(warnung[2], /Fix: start the nexus-memory service/)
  assert.match(warnung[3], /memories are safe and not lost/)
  assert.match(warnung[4], /Tell your user/)
}))

fall('gesund: buildSelfCheckWarning() ist leer und raeumt die Warnung weg', () => mitDaten((dir) => {
  writeSelfCheck(false, 'kaputt', 'reparieren')
  assert.equal(buildSelfCheckWarning().length, 5, 'Warnung muss bis zur Heilung bleiben')

  writeSelfCheck(true, '', 'start the nexus-memory service (127.0.0.1:9122)')
  assert.deepEqual(buildSelfCheckWarning(), [], 'nach ok=true darf keine Warnung mehr kommen')
  assert.equal(JSON.parse(readFileSync(datei(dir), 'utf8')).ok, true)
}))

fall('nicht beschreibbarer Ordner wirft nicht und warnt trotzdem', () => mitDaten((dir) => {
  // Eine regulaere Datei im Pfad: mkdirSync scheitert mit ENOTDIR — derselbe
  // Effekt wie ein gesperrtes Home, nur ohne chmod.
  const blocker = path.join(dir, 'blocker')
  writeFileSync(blocker, 'kein Ordner')
  process.env.NEXUS_DATA_DIR = path.join(blocker, 'nested')

  assert.doesNotThrow(() => writeSelfCheck(false, 'Dienst nicht erreichbar', 'dienst starten'))
  const warnung = buildSelfCheckWarning()
  assert.equal(warnung[0], '## Nexus Memory self-check: NOT WORKING',
    'der Befund muss auch ohne Datei sichtbar bleiben')
  assert.ok(!existsSync(path.join(blocker, 'nested')), 'es darf nichts angelegt werden')
}))

fall('Agent-ID wird im Dateinamen saniert, im Inhalt roh gelassen', () =>
  mitDaten((dir) => {
    // Ein Pfadtrenner in der ID duerfte nie aus dem Datenordner herausfuehren.
    writeSelfCheck(true, '', 'x')
    const name = 'agent-selfcheck-..-..-evil-id.json'
    assert.ok(existsSync(path.join(dir, name)), 'sanierter Dateiname fehlt: ' + name)
    assert.equal(JSON.parse(readFileSync(path.join(dir, name), 'utf8')).agent_id, '../../evil id!')
  }, '../../evil id!'))

let fehlgeschlagen = 0
for (const [titel, fn] of faelle) {
  try {
    fn()
    console.log('ok   ' + titel)
  } catch (error) {
    fehlgeschlagen += 1
    console.log('FAIL ' + titel)
    console.log('     ' + String(error?.message ?? error).split('\n').slice(0, 6).join('\n     '))
  }
}
console.log(`\n${faelle.length - fehlgeschlagen}/${faelle.length} bestanden`)
process.exit(fehlgeschlagen === 0 ? 0 : 1)

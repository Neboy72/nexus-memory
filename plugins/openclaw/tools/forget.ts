import { Type } from "@sinclair/typebox"
import type { OpenClawPluginApi } from "openclaw/plugin-sdk"
import type { Embedder } from "../lib/embedder.ts"
import type { QdrantClient } from "../lib/qdrant-client.ts"
import { scopeBundle, scopeVisible, visibleAccessLevels } from "../lib/qdrant-client.ts"
import type { NexusConfig } from "../lib/config.ts"
import { limitText, PREVIEW_MAX } from "../lib/text-preview.ts"
import { toolCallAccessLevel, toolCallOwnerVerified } from "../lib/turn-context.ts"
import { removeQueuedCaptures } from "../hooks/capture-retry-queue.ts"
import { log } from "../logger.ts"

/**
 * Minimum vector-search score for the "forget by query" path. Vector search
 * ALWAYS returns the nearest hits, however bad — without this threshold an
 * unrelated memory would be silently deleted.
 */
// OCR-6 (maintainability low, L655): the confidence threshold is now a
// deployment-tunable config field (forgetMinScore, default 0.8) instead of a
// hardcoded literal.

/**
 * OCR-6 (maintainability low, L664): the lookup-failure envelope was
 * duplicated across the by-id and by-query paths (and a later fix to one copy
 * could drift from the others). One shared error envelope instead.
 */
function lookupFailedEnvelope(logPrefix: string, err: unknown) {
  log.error(`${logPrefix} lookup failed`, err)
  return {
    isError: true as const,
    content: [
      {
        type: "text" as const,
        text: "Memory lookup failed (Qdrant error), delete skipped. Retry shortly.",
      },
    ],
  }
}

/**
 * Protection rules are ordinary memories with payload.category === "rule".
 * They must never be removable through the agent's forget tool (ClawHub
 * finding 0.22.100): otherwise an agent deletes the rule that protects a file
 * and then deletes the file. Protection status is determined ONLY by the
 * category, never by the rule's keywords (a rule without a keyword is still
 * a rule). Legacy points without a category field remain ordinary memories.
 */
function protectionRuleRefusedEnvelope() {
  return {
    isError: true as const,
    content: [
      {
        type: "text" as const,
        text: "Delete refused: protection rules cannot be forgotten.",
      },
    ],
  }
}

/**
 * Deletion is an owner action (ClawHub 0.22.102, CWE-862): visibility must
 * never double as a delete permission. Only a fresh, sender-bound, verified
 * owner of a non-shared provider-/account-qualified room may forget a memory.
 * Everything else — no/bad binding, stale marker/observation, identity
 * mismatch, unverified owner, missing ownerUserIds/senderId — is refused
 * before any Qdrant lookup, search, delete or queue cleanup.
 */
function ownerRequiredRefusedEnvelope() {
  return {
    isError: true as const,
    content: [
      {
        type: "text" as const,
        text: "Delete refused: only the verified owner can forget memories.",
      },
    ],
  }
}

function isProtectionRulePayload(
  payload: Record<string, unknown> | undefined | null,
): boolean {
  return payload?.category === "rule"
}

export function registerForgetTool(
  api: OpenClawPluginApi,
  embedder: Embedder,
  qdrantClient: QdrantClient,
  cfg: NexusConfig,
  toolName = "nexus_forget",
): void {
  api.registerTool(
    {
      name: toolName,
      label: "Nexus Memory Forget",
      description:
        "Forget/delete a memory. Provide a memoryId for direct deletion, or a query to find and delete the closest match.",
      parameters: Type.Object({
        memoryId: Type.Optional(
          Type.String({ description: "Direct memory ID to delete" }),
        ),
        query: Type.Optional(
          Type.String({ description: "Search query — finds and deletes the closest match" }),
        ),
      }),
      async execute(
        toolCallId: string,
        params: { memoryId?: string; query?: string },
      ) {
        const memoryId = params.memoryId
        const query = params.query
        // OCR-5 (bug low): whitespace-only values ("   ") passed `.length > 0`
        // and hit the lookup/delete path with a meaningless id/query. Trim
        // before the emptiness check so a blank string is "missing" like it
        // should be.
        // OCR-6 (bug medium): the guards trimmed, but the DISPATCH used the raw
        // values — `"   "` with a real query passed hasMemoryId===false yet was
        // truthy in `if (memoryId)`, silently taking the direct-delete path and
        // ignoring the query; a padded id/query went verbatim to
        // scrollPointStrict/delete/embed. Normalize once, use everywhere.
        const normMemoryId = typeof memoryId === "string" ? memoryId.trim() : undefined
        const normQuery = typeof query === "string" ? query.trim() : undefined
        const hasMemoryId = typeof normMemoryId === "string" && normMemoryId.length > 0
        const hasQuery = typeof normQuery === "string" && normQuery.length > 0

        // Owner gate FIRST (ClawHub 0.22.102, CWE-862): deletion requires a
        // fresh, sender-bound, verified owner of a non-shared room, checked
        // before any Qdrant lookup/search/delete or queue access. The read
        // level below governs visibility only, never deletion permission.
        if (!toolCallOwnerVerified(toolCallId)) {
          log.warn("forget tool: delete refused — requester is not the verified owner")
          return ownerRequiredRefusedEnvelope()
        }

        // Read level from THIS call's session, not from the config (ClawHub
        // audit 1.22.0, session-bound since 1.22.4): a group turn — and every
        // call that is not bound to a session with a fresh marker — is
        // "public", so a tool call can neither find (delete-by-query) nor
        // remove (by id) a private memory while the agent sits in a shared
        // context, nor inherit another session's turn verdict. Same rule as
        // nexus_search and the graph tools (lib/turn-context.ts).
        const accessLevel = toolCallAccessLevel(cfg.accessLevel, toolCallId)

        // Ambiguous input must never silently pick one of the two paths:
        // `memoryId` takes precedence today, so a stray query would be ignored.
        if (hasMemoryId && hasQuery) {
          return {
            isError: true,
            content: [
              {
                type: "text" as const,
                text: "Provide either memoryId OR query, not both.",
              },
            ],
          }
        }

        // Direct delete by ID
        if (normMemoryId) {
          log.debug(`forget tool: direct delete id="${normMemoryId}"`)

          try {
            // Verify the point exists BEFORE deleting: Qdrant's delete is a
            // no-op for an unknown id, so the tool used to report "Memory
            // forgotten." for ids that were never there.
            // scrollPointStrict (not scrollPoint) is used so a transient
            // Qdrant failure throws instead of returning null — otherwise a
            // 500/403/network error was indistinguishable from a 404 and the
            // caller was told "id does not exist" (unrecoverable-looking) for
            // what is actually a retryable outage.
            let existing: { id: string; payload?: Record<string, unknown> } | null = null
            try {
              existing = await qdrantClient.scrollPointStrict(normMemoryId)
            } catch (err) {
              // Fail-closed on a lookup error: do NOT delete (deleting on an
              // unverified id is the unsafe direction). The caller can retry.
              // OCR-5 (bug medium): this branch returned WITHOUT isError —
              // MCP clients that only inspect isError treated a failed,
              // skipped delete as a successful outcome (the only signal was
              // prose). A skipped delete is a FAILURE: mark it.
              return lookupFailedEnvelope("forget tool (by ID)", err)
            }

            if (existing === null) {
              return {
                content: [
                  { type: "text" as const, text: "Memory not found (id does not exist)." },
                ],
              }
            }

            // OCR-6 (security high): the direct-id path performed NO
            // access-level check — anyone who knew or guessed an id could
            // delete memories outside its visibility scope, while the query
            // path always constrains via cfg.accessLevel. The point payload
            // carries access_level: fail closed (skip) when the memory's
            // level is not visible to this agent.
            const existingPayload = existing.payload as Record<string, unknown> | undefined
            const memoryLevel = String(existingPayload?.access_level ?? "")
            if (!visibleAccessLevels(accessLevel).includes(memoryLevel)) {
              log.warn(
                `forget tool: delete refused — memory access_level "${memoryLevel}" not visible at agent level "${accessLevel}"`,
              )
              return {
                isError: true,
                content: [
                  {
                    type: "text" as const,
                    text: "Delete refused: this memory is outside your access level.",
                  },
                ],
              }
            }

            // ClawHub audit 20.11.2026 (MCP07): visibility has TWO independent
            // dimensions, access_level and scope. The query path always carries
            // a scope filter; this direct-id path checked only the level, so a
            // caller who knew an id could delete a memory living in another
            // bundle's scope. Same predicate as the graph tools, same three
            // cases: shared scope, this bundle, and legacy records with no
            // scope field.
            if (!scopeVisible(existingPayload, scopeBundle(cfg))) {
              log.warn(
                `forget tool: delete refused — memory scope "${String(existingPayload?.scope)}" not visible for bundle "${scopeBundle(cfg)}"`,
              )
              return {
                isError: true,
                content: [
                  {
                    type: "text" as const,
                    text: "Delete refused: this memory is outside your scope.",
                  },
                ],
              }
            }

            if (isProtectionRulePayload(existingPayload)) {
              log.warn(
                `forget tool: delete refused — protection rule (category=rule) id="${normMemoryId}"`,
              )
              return protectionRuleRefusedEnvelope()
            }

            await qdrantClient.delete(normMemoryId)

            // The queue (ClawHub audit 1.22.0): a capture that failed to store
            // earlier still sits in capture-retry-queue.jsonl and would come
            // back on the next drain. Drop it here; never fails the delete.
            const queuedText =
              (existing.payload as Record<string, unknown> | undefined)?.text
            const dropped = await removeQueuedCaptures(
              normMemoryId,
              typeof queuedText === "string" ? queuedText : undefined,
            )
            if (dropped > 0) {
              log.info(`forget tool: ${dropped} queued capture(s) removed (id=${normMemoryId})`)
            }

            return {
              content: [{ type: "text" as const, text: "Memory forgotten." }],
            }
          } catch (err) {
            log.error("forget tool (by ID) failed", err)
            return {
              isError: true,
              content: [
                {
                  type: "text" as const,
                  text: "Operation failed. Details are in the server log.",
                },
              ],
            }
          }
        }

        // Search-then-delete by query
        if (normQuery) {
          log.debug(`forget tool: search-then-delete query="${normQuery}"`)

          try {
            const queryVector = await embedder.embed(normQuery)
            const results = await qdrantClient.searchByVector(queryVector, 5, accessLevel)

            if (results.length === 0) {
              return {
                content: [
                  { type: "text" as const, text: "No matching memory found to forget." },
                ],
              }
            }

            const target = results[0]

            // Guard against a low-confidence match: refuse to delete when the
            // best hit is below the threshold, and ask for a precise query or
            // a direct memory_id instead.
            if (target.score < cfg.forgetMinScore) {
              // OCR-6 (bug medium): a refused deletion is a non-performed
              // deletion — consistent isError signalling with the other
              // skipped-delete branches.
              return {
                isError: true,
                content: [
                  {
                    type: "text" as const,
                    text:
                      `Unsicher (Score ${target.score.toFixed(3)} unter Threshold ` +
                      `${cfg.forgetMinScore}) — bitte mit memory_id löschen oder ` +
                      `präziser formulieren.`,
                  },
                ],
              }
            }

            // Schutzregeln sind normale Eintraege mit category "rule"; der
            // Suchtreffer traegt die Kategorie aus mapHit. Fail-closed: ein
            // Regel-Treffer wird nicht geloescht (auch keine Queue bereinigt).
            if (target.category === "rule") {
              log.warn(
                `forget tool: delete refused — protection rule (category=rule) id="${target.id}"`,
              )
              return protectionRuleRefusedEnvelope()
            }

            // OCR-5 (bug low): the query path deleted optimistically —
            // Qdrant's delete is a NO-OP for an unknown id, so a target found
            // by the earlier recall could vanish (or never exist under this
            // id) and the tool still reported "Forgot". Verify existence
            // right before the irreversible call; a vanished target reports
            // not-found instead of a false success.
            try {
              const stillThere = await qdrantClient.scrollPointStrict(target.id)
              if (stillThere === null) {
                // OCR-6 (bug medium): a vanished target is a non-performed
                // deletion — clients that only inspect isError must not read
                // it as a successful forget (same signalling as the other
                // skipped-delete branches).
                return {
                  isError: true,
                  content: [
                    {
                      type: "text" as const,
                      text: "Memory vanished between search and delete (already gone?). Nothing was deleted.",
                    },
                  ],
                }
              }
              // Schutz gegen Tausch zwischen Suche und Loeschen: die
              // Kategorie unmittelbar vor dem finalen Delete erneut am
              // tatsaechlich geladenen Payload pruefen (sofern vorhanden).
              if (
                stillThere.payload &&
                isProtectionRulePayload(stillThere.payload)
              ) {
                log.warn(
                  `forget tool: delete refused — protection rule (category=rule) id="${target.id}" (re-check)`,
                )
                return protectionRuleRefusedEnvelope()
              }
            } catch (verifyErr) {
              return lookupFailedEnvelope("forget tool (by query)", verifyErr)
            }
            await qdrantClient.delete(target.id)

            // Same queue cleanup as the by-id path — this is the path an agent
            // is most likely to take, so it must not leave a retryable copy.
            const dropped = await removeQueuedCaptures(target.id, target.text)
            if (dropped > 0) {
              log.info(`forget tool: ${dropped} queued capture(s) removed (id=${target.id})`)
            }

            const preview = limitText(target.text, PREVIEW_MAX)
            return {
              content: [{ type: "text" as const, text: `Forgot: "${preview}"` }],
            }
          } catch (err) {
            log.error("forget tool (by query) failed", err)
            return {
              isError: true,
              content: [
                {
                  type: "text" as const,
                  text: "Operation failed. Details are in the server log.",
                },
              ],
            }
          }
        }

        return {
          content: [
            {
              type: "text" as const,
              text: "Provide a query or memoryId to forget.",
            },
          ],
        }
      },
    },
    { name: toolName },
  )
}
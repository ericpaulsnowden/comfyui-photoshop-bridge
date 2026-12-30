/**
 * @file Client-side handoff cache. Seeded from `GET /cpsb/status` at setup
 * and kept in sync by re-fetching on every `cpsb.status` / `cpsb.updated`
 * event (the payloads of those events are partial — PROTOCOL.md §5 — so a
 * full re-sync is simpler and more robust than hand-merging deltas; handoff
 * volume is inherently low and the server already caps the list at 200).
 *
 * This module answers "does node X have an active handoff" for menu
 * building (`menu.js`), holds the reverse-chronological list + tier status
 * for the sidebar gallery (`gallery.js`), and resolves a handoff's original
 * source ref for `pasteback.js`'s batch-slot matching. It does not itself
 * paste images into nodes or draw badges — `pasteback.js` and `badges.js`
 * subscribe to the raw `cpsb.*` events independently via `api.js` for that,
 * since they need each event's own payload, not the resynced cache.
 */

import { app } from '../../../scripts/app.js'
import * as api from './api.js'

/** Handoff statuses that count as "this node has an active round trip". */
const ACTIVE_STATUSES = new Set(['pending', 'editing', 'edited'])

/** @type {Map<string, import('./api.js').CpsbHandoffMeta>} */
const handoffsById = new Map()

/**
 * The backend's own reported version (`CpsbStatusResponse.server_version`,
 * PROTOCOL.md §2/§9), or `null` before the first `/cpsb/status` response
 * lands. See {@link getServerVersion}.
 * @type {string | null}
 */
let serverVersion = null

/**
 * Extensions the backend's Load PSD node accepts
 * (`CpsbStatusResponse.load_psd_extensions`), or `null` before the first
 * `/cpsb/status` response lands or when an older backend doesn't report
 * them. See {@link getLoadPsdExtensions}.
 * @type {string[] | null}
 */
let loadPsdExtensions = null

// Optimistic defaults until the first /cpsb/status response lands: menu.js
// only uses these to *disable* an item early as a courtesy (see menu.js),
// and /cpsb/open remains the authoritative gate either way — so defaulting
// to "available" avoids a menu item flashing disabled for the brief window
// before the initial fetch resolves, in exchange for the (harmless) reverse
// case of a click that fails with a clear error instead.
const tier = {
  tier1Available: true,
  tier1Reason: /** @type {string | null} */ (null),
  tier2Connected: false,
  psVersion: /** @type {string | null} */ (null)
}

/** @type {Set<() => void>} */
const listeners = new Set()

let initPromise = /** @type {Promise<void> | null} */ (null)
let refreshPromise = /** @type {Promise<void> | null} */ (null)
/** A refresh was requested while one was in flight (see {@link refresh}). */
let refreshDirty = false

function notify() {
  for (const listener of listeners) {
    try {
      listener()
    } catch (error) {
      api.warn('state subscriber threw', error)
    }
  }
}

function applyStatusResponse(
  /** @type {import('./api.js').CpsbStatusResponse} */ response
) {
  handoffsById.clear()
  for (const meta of response.handoffs ?? []) {
    handoffsById.set(meta.handoff_id, meta)
  }
  tier.tier1Available = !!response.tier1_available
  tier.tier1Reason = response.tier1_reason ?? null
  tier.tier2Connected = !!response.tier2_connected
  tier.psVersion = response.ps_version ?? null
  serverVersion = response.server_version ?? null
  loadPsdExtensions = Array.isArray(response.load_psd_extensions)
    ? response.load_psd_extensions
    : null
}

/**
 * Re-fetches `/cpsb/status` and replaces the cache. A call made while a
 * fetch is already in flight cannot share that response — the server may
 * have answered before the change that prompted this call — so it marks the
 * fetch dirty and ONE follow-up fetch runs after the current one settles
 * (any number of calls during a fetch coalesce into that single extra
 * fetch). The returned promise resolves after the follow-up too.
 * @returns {Promise<void>}
 */
export function refresh() {
  if (refreshPromise) {
    refreshDirty = true
    return refreshPromise
  }
  refreshPromise = (async () => {
    do {
      refreshDirty = false
      try {
        applyStatusResponse(await api.getStatus())
        notify()
      } catch (error) {
        api.warn('failed to refresh /cpsb/status', error)
      }
    } while (refreshDirty)
  })().finally(() => {
    refreshPromise = null
  })
  return refreshPromise
}

/**
 * Seeds the cache from `/cpsb/status` and subscribes to the events that
 * invalidate it. Safe to call more than once — subsequent calls return the
 * same promise as the first.
 * @returns {Promise<void>}
 */
export function initState() {
  if (initPromise) return initPromise
  // Attach listeners synchronously before the first await so no event can
  // arrive un-observed while the initial fetch is in flight; the handlers
  // just trigger a full refresh, so an event racing the initial fetch is
  // self-healing either way.
  api.onStatusChanged(() => {
    refresh()
  })
  api.onUpdated(() => {
    refresh()
  })
  api.onTier2Changed((detail) => {
    tier.tier2Connected = !!detail.connected
    tier.psVersion = detail.ps_version ?? null
    notify()
  })
  initPromise = refresh()
  return initPromise
}

/**
 * @param {() => void} callback - Invoked (no args) whenever the cache
 * changes; re-read state via the getters below.
 * @returns {() => void} Unsubscribe function.
 */
export function subscribe(callback) {
  listeners.add(callback)
  startWorkflowWatch()
  return () => {
    listeners.delete(callback)
    if (listeners.size === 0) stopWorkflowWatch()
  }
}

// The ComfyUI frontend emits no event extensions can rely on when the user
// switches workflow tabs (`graphChanged` fires on edits, not reliably on a
// switch), yet workflow-scoped views (the gallery's Reveal) depend on the
// active workflow. So while anything is subscribed, a cheap poll of the
// active workflow's name notifies subscribers when it changes.
const WORKFLOW_WATCH_MS = 500
let workflowWatchTimer = /** @type {ReturnType<typeof setInterval> | null} */ (null)
let watchedWorkflowName = /** @type {string | undefined} */ (undefined)

function startWorkflowWatch() {
  if (workflowWatchTimer !== null) return
  watchedWorkflowName = getWorkflowName()
  workflowWatchTimer = setInterval(() => {
    const name = getWorkflowName()
    if (name === watchedWorkflowName) return
    watchedWorkflowName = name
    notify()
  }, WORKFLOW_WATCH_MS)
}

function stopWorkflowWatch() {
  if (workflowWatchTimer !== null) clearInterval(workflowWatchTimer)
  workflowWatchTimer = null
}

/**
 * @param {string} handoffId
 * @returns {import('./api.js').CpsbHandoffMeta | undefined}
 */
export function getHandoffById(handoffId) {
  return handoffsById.get(handoffId)
}

/**
 * @returns {string | undefined} The active workflow's base filename, best
 * effort — `undefined` when unavailable (unsaved workflow, or a frontend
 * without `extensionManager.workflow`). Shared by `menu.js` (the
 * `workflow_name` field of every `/cpsb/open` body) and
 * {@link getActiveHandoffForNode} (workflow scoping) so both always use one
 * implementation.
 */
export function getWorkflowName() {
  try {
    return app.extensionManager?.workflow?.activeWorkflow?.filename || undefined
  } catch {
    return undefined
  }
}

/**
 * Mirrors the backend's workflow-scoping rule exactly: when BOTH the
 * current workflow name and the candidate handoff's `workflow_name` are
 * non-empty they must be equal; when EITHER is empty, it counts as a match
 * (wildcard fallback, so handoffs from unsaved/unnamed workflows are never
 * orphaned behind a name they don't have).
 * @param {string | undefined} candidateName
 * @returns {boolean}
 */
export function workflowMatches(candidateName) {
  const current = getWorkflowName() || ''
  const candidate = candidateName || ''
  if (!current || !candidate) return true
  return current === candidate
}

/**
 * The most recent non-terminal handoff for a node, if any — used to decide
 * between "Open in Photoshop" and "Edit Original / Start Fresh" in the
 * context menu. Scoped by workflow name via {@link workflowMatches}: node
 * ids are only unique within one workflow, so without this, node "17" in
 * workflow B would cross-match an active handoff belonging to node "17" in
 * workflow A.
 *
 * Deliberately does NOT check whether the returned handoff's own recorded
 * `source` still corresponds to whatever `nodeId`'s node currently displays
 * — a match here is "active, for this node id, in a compatible workflow",
 * nothing about image identity. That is enough for node ids that are never
 * reused (the common case), but an empty workflow name is a wildcard on
 * BOTH sides ({@link workflowMatches}), and node ids are plain small
 * integers assigned per-workflow — so a handoff from an EARLIER session, or
 * from a DIFFERENT unsaved workflow, can still satisfy every check here
 * while belonging to a completely different image than the one the node
 * currently shows. This function is intentionally kept dependency-free of
 * node-shape concerns (no `node.imgs`/widget access, no `loadpsd.js`/
 * `compose.js` imports — importing the latter here would in fact create a
 * cycle, since `compose.js` already imports this module), so the
 * source-identity gate is the caller's *matches*: see `menu.js`'s
 * `activeHandoffMatches`. It filters the candidates rather than judging the
 * newest one, because a node showing a batch has one handoff per image. Pass
 * one at any future call site that offers to re-open "the same" file.
 * @param {string} nodeId
 * @param {(meta: import('./api.js').CpsbHandoffMeta) => boolean} [matches]
 * @returns {import('./api.js').CpsbHandoffMeta | undefined}
 */
export function getActiveHandoffForNode(nodeId, matches = () => true) {
  let best
  for (const meta of handoffsById.values()) {
    if (meta.origin_node_id !== nodeId) continue
    if (!ACTIVE_STATUSES.has(meta.status)) continue
    if (!workflowMatches(meta.workflow_name)) continue
    if (!matches(meta)) continue
    if (!best || meta.created_ts > best.created_ts) best = meta
  }
  return best
}

/**
 * Full handoff list, newest first (server order is preserved verbatim).
 * @returns {import('./api.js').CpsbHandoffMeta[]}
 */
export function getAllHandoffs() {
  return Array.from(handoffsById.values())
}

/**
 * Whether the page is being browsed via a non-local hostname (e.g. ComfyUI
 * started with `--listen`, reached by LAN address). PROTOCOL.md §7: this is
 * an INFORMATIONAL signal only — it must never gate Tier 1, because Tier 1
 * only requires Photoshop on the SERVER's machine, and a LAN hostname says
 * nothing about where the server (or the user) physically is. A common
 * false positive is browsing the same machine that runs both ComfyUI and
 * Photoshop through its LAN address.
 * @returns {boolean}
 */
export function isRemoteBrowsingLikely() {
  const host = window.location.hostname
  return host !== '' && host !== 'localhost' && host !== '127.0.0.1' && host !== '::1'
}

/**
 * @returns {string | null} The backend's own reported version
 * (PROTOCOL.md §2/§9), or `null` before the first `/cpsb/status` response
 * lands. Compare against `api.FRONTEND_VERSION` for the version-mismatch
 * check (cpsb.js `setup`); surfaced read-only in settings.js and gallery.js.
 */
export function getServerVersion() {
  return serverVersion
}

/**
 * @returns {string[] | null} Lower-case extensions (with the dot) the
 * backend's Load PSD node accepts — TIFF always, plus AVIF etc. only when the
 * server's Pillow decodes them natively — or `null` until known. loadpsd.js
 * falls back to its own static list on `null`.
 */
export function getLoadPsdExtensions() {
  return loadPsdExtensions
}

/**
 * @typedef {Object} CpsbTierInfo
 * @property {boolean} tier1Available - Server-reported availability — the
 * sole authority on Tier 1 (PROTOCOL.md §7); no client-side gating applies.
 * @property {string | null} tier1Reason - Server reason when unavailable.
 * @property {boolean} tier1Effective - Equal to `tier1Available`; retained
 * as the name menu.js branches on.
 * @property {string} tier1EffectiveReason - Human-readable reason to show in
 * a disabled-menu-item tooltip; empty string when Tier 1 is available.
 * @property {boolean} tier2Connected
 * @property {string | null} psVersion
 */

/**
 * @returns {CpsbTierInfo}
 */
export function getTierInfo() {
  const tier1Effective = tier.tier1Available
  const tier1EffectiveReason = tier1Effective
    ? ''
    : tier.tier1Reason || 'Photoshop is not available on this server.'
  return {
    tier1Available: tier.tier1Available,
    tier1Reason: tier.tier1Reason,
    tier1Effective,
    tier1EffectiveReason,
    tier2Connected: tier.tier2Connected,
    psVersion: tier.psVersion
  }
}

/**
 * Derives the display status for a handoff, materializing the client-only
 * "closed" pseudo-status (gallery overhaul, 2026-07-22): an `editing`
 * handoff whose Tier-2 plugin has reported its document CLOSED
 * (`meta.plugin_doc_open === false` — `cpsb/handoff.py`'s
 * `HandoffMeta.plugin_doc_open`, set by the plugin's own `document_closed`
 * message, never guessed). Replaces the old time-based "stale after 1h"
 * heuristic, which had no plugin involvement and could only ever guess —
 * with no Tier-2 plugin ever having reported (`plugin_doc_open` stays
 * `null`/absent, Tier-1-only or no plugin connected this session), an
 * `editing` handoff still just reads `editing`, honestly, for as long as it
 * takes: there is genuinely no way to know otherwise.
 * @param {import('./api.js').CpsbHandoffMeta} meta
 * @returns {import('./api.js').CpsbStatus | "closed"}
 */
export function getDisplayStatus(meta) {
  if (meta.status === 'editing' && meta.plugin_doc_open === false) {
    return 'closed'
  }
  return meta.status
}

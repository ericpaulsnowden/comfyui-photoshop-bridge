/**
 * @file Handles the `cpsb.updated` event (PLAN.md §3, PROTOCOL.md §5): an
 * edit arrived from Photoshop and needs to land back in the graph.
 *
 * Widget value format verified against `Comfy-Org/ComfyUI_frontend`
 * `src/scripts/app.ts` (`ComfyApp.pasteFromClipspace`) and every other
 * builder of this string across the codebase (e.g.
 * `src/composables/painter/usePainter.ts`,
 * `src/extensions/core/load3d.ts`):
 * `(subfolder ? subfolder + "/" : "") + filename + (type ? " [" + type + "]" : "")` —
 * exactly the clipspace precedent PLAN.md §3 calls out.
 *
 * Node-preview refresh uses `app.nodeOutputs[node.id]` + `node.imgs` +
 * `graph.setDirtyCanvas`, the same extension-reachable surface
 * `pasteFromClipspace` itself updates for canvas-mode rendering — the
 * *internal* Vue node-output Pinia store it also updates
 * (`useNodeOutputStore().updateNodeImages`) is not importable from
 * third-party code, so this mirrors clipspace at the level actually exposed
 * to extensions, matching PLAN.md §3's own description ("mirrors clipspace's
 * onClipspaceEditorSave").
 *
 * "Add as node" uses `LiteGraph.createNode` + `graph.add`, reached via
 * `window.LiteGraph` — confirmed as the intentional backward-compatibility
 * surface for third-party extensions in
 * `src/composables/useGlobalLitegraph.ts` ("Assign all properties of
 * LiteGraph to window to make it backward compatible"), invoked from
 * `GraphCanvas.vue` well before any extension's `setup()` runs. `app.ts`'s
 * own public export surface does not re-export `LiteGraph`, so the global is
 * the correct, documented-by-intent way to reach it from here.
 */

import { app } from '../../../scripts/app.js'
import * as api from './api.js'
import { nodeOutputKey, sameRef } from './image_refs.js'
import * as state from './state.js'
import * as ui from './ui.js'

/**
 * @param {import('./api.js').CpsbImageRef} ref
 * @returns {string} e.g. `"photoshop/a1b2c3d4/edit_002.png [input]"` (the
 * managed-folder segment is whatever `ref.subfolder` actually says, per
 * `docs/PROTOCOL.md` §1/§2 — server-configurable, default `"photoshop"`).
 */
function buildWidgetValue({ filename, subfolder, type }) {
  return `${subfolder ? subfolder + '/' : ''}${filename}${type ? ` [${type}]` : ''}`
}

/**
 * Looks a node up by id, tolerating the string/number mismatch between
 * PROTOCOL.md ids (`origin_node_id` is a string) and litegraph node ids
 * (numbers for ordinary graphs). On current `Comfy-Org/ComfyUI_frontend`
 * main this is technically unnecessary: `LGraph.ts` declares
 * `_nodes_by_id: Record<NodeId, LGraphNode> = {}` — a **plain object, not a
 * Map** — and `getNodeById` indexes it directly, so a string id coerces to
 * the same property key as its numeric twin. But that is an implementation
 * detail, so when the raw lookup misses, a numeric retry covers any future
 * frontend that switches to strict-keyed storage.
 * @param {string | number} id
 * @returns {import('../../../scripts/app.js').LGraphNode | null}
 */
export function getNodeByIdFlexible(id) {
  const graph = app.graph
  if (!graph || typeof graph.getNodeById !== 'function') return null
  const direct = graph.getNodeById(id)
  if (direct) return direct
  if (typeof id === 'string' && id.trim() !== '') {
    const numeric = Number(id)
    const found = Number.isFinite(numeric) ? graph.getNodeById(numeric) : null
    if (found) return found
  }
  // A node inside a subgraph: ComfyUI keeps node ids unique across the
  // workflow's subgraphs, which are all listed on the root graph.
  for (const subgraph of graph.subgraphs?.values?.() ?? []) {
    const inner = subgraph.getNodeById?.(id)
    if (inner) return inner
  }
  return null
}

/**
 * The origin node of a handoff, but only when the handoff belongs to the
 * workflow that is open right now (`state.workflowMatches`: equal names, or
 * either side empty = wildcard). Every workflow tab shares one `app.graph`
 * and node ids are small per-workflow integers, so a bare id lookup can
 * return a DIFFERENT workflow's node that happens to share the id — this is
 * the lookup to use whenever a handoff (not a bare node id) names the node.
 * @param {import('./api.js').CpsbHandoffMeta | null | undefined} meta
 * @returns {import('../../../scripts/app.js').LGraphNode | null}
 */
export function getNodeForHandoff(meta) {
  if (!meta || !state.workflowMatches(meta.workflow_name)) return null
  return getNodeByIdFlexible(meta.origin_node_id)
}

/**
 * Locates which of the node's currently displayed images belongs to this
 * handoff: the slot either still shows the handoff's original source image,
 * or already shows a *previous* edit of the same handoff from an earlier
 * round trip — without the second clause, a multi-save session would stop
 * matching after the first edit replaced the source in that slot.
 *
 * Every edit of one handoff lives in the same on-disk folder for the
 * handoff's whole lifetime (PROTOCOL.md §1), so the just-arrived edit's own
 * `subfolder` — read verbatim from the triggering `cpsb.updated` payload,
 * never reconstructed from a hardcoded literal — is also every earlier
 * edit's subfolder. The managed folder name is server-configurable (default
 * `"photoshop"`, PROTOCOL.md §1/§2), so this must never assume a literal
 * like `"cpsb"`.
 * @param {import('../../../scripts/app.js').LGraphNode} node
 * @param {string} editSubfolder - The handoff's actual edit subfolder, taken
 * verbatim from the triggering event (see {@link refreshNodePreview}).
 * @param {import('./api.js').CpsbImageRef | null} sourceRef
 * @returns {number} Index into `node.imgs`, or -1 if no slot matches.
 */
function findEditedSlot(node, editSubfolder, sourceRef) {
  if (!Array.isArray(node.imgs)) return -1
  for (let i = 0; i < node.imgs.length; i++) {
    const parsed = api.parseImageRef(node.imgs[i]?.src)
    if (!parsed) continue
    if (sameRef(parsed, sourceRef) || (editSubfolder && parsed.subfolder === editSubfolder))
      return i
  }
  return -1
}

/**
 * @param {import('../../../scripts/app.js').LGraphNode} node
 * @returns {import('../../../scripts/app.js').IBaseWidget | undefined}
 */
function findImageWidget(node) {
  return node.widgets?.find((w) => w.name === 'image' && w.type !== 'button')
}

/**
 * Refreshes what the node actually displays: a fresh `<img>` sourced from
 * ComfyUI's own `/view`, `node.imgs`/`imageIndex`, `app.nodeOutputs`, and a
 * canvas repaint. Safe to call even when the widget's own callback already
 * did some of this — cheap and idempotent.
 *
 * Batch-aware: when the handoff context identifies which of the node's N
 * displayed images the edit belongs to ({@link findEditedSlot}), only that
 * slot is replaced — in `node.imgs` (with `imageIndex` moved to the replaced
 * slot) and in the matching `app.nodeOutputs` entry (preserving array length
 * and order) — so an edit returning to a batch SaveImage/Preview node never
 * clobbers the other N-1 previews. ComfyUI's Vue nodes leave `node.imgs`
 * empty while a batch is shown as a grid, so the output entry is matched on
 * its own, and replaced as a new object: that is what makes them redraw.
 * Only when neither names the image (e.g. the node re-rendered with different
 * images since the handoff was opened) does it fall back to replacing the
 * whole preview with the edit — unless `keepNewer`, for a node whose newer
 * images are results in their own right.
 * @param {import('../../../scripts/app.js').LGraphNode} node
 * @param {import('./api.js').CpsbImageRef} ref
 * @param {{handoffId?: string, sourceRef?: import('./api.js').CpsbImageRef | null, keepNewer?: boolean}} [context]
 */
function refreshNodePreview(node, ref, { handoffId, sourceRef, keepNewer = false } = {}) {
  const img = new Image()
  img.src = api.viewUrl(ref)
  const entry = { filename: ref.filename, subfolder: ref.subfolder, type: ref.type }
  // ref.subfolder is this handoff's actual edit subfolder, taken verbatim
  // from the triggering event/response payload (see findEditedSlot) — never
  // a hardcoded literal.
  const slot = handoffId ? findEditedSlot(node, ref.subfolder, sourceRef ?? null) : -1
  const outputKey = nodeOutputKey(node)
  const outputs = app.nodeOutputs?.[outputKey]
  const shown = Array.isArray(outputs?.images) ? outputs.images : []
  let outputIndex = handoffId
    ? shown.findIndex(
        (im) => im && (sameRef(im, sourceRef) || (im.subfolder || '') === ref.subfolder)
      )
    : -1
  // Else the parallel index, when the two lists are congruent.
  if (outputIndex < 0 && shown.length === node.imgs?.length) outputIndex = slot

  if (slot < 0 && outputIndex < 0) {
    if (keepNewer && (node.imgs?.length || shown.length)) return
    node.imgs = [img]
    node.imageIndex = 0
    if (app.nodeOutputs) app.nodeOutputs[outputKey] = { images: [entry] }
  }
  if (slot >= 0) {
    node.imgs[slot] = img
    node.imageIndex = slot
  }
  if (outputIndex >= 0) {
    app.nodeOutputs[outputKey] = {
      ...outputs,
      images: shown.map((im, i) => (i === outputIndex ? entry : im))
    }
  }
  node.graph?.setDirtyCanvas(true, false)
}

/**
 * Sets the node's image widget to the new edit, fires its callback, and
 * refreshes the preview. Returns whether a widget was found at all — a
 * Photoshop Bridge node may not expose one (PROTOCOL.md §5: "same on its
 * widget if present"), in which case the status badge is the only signal
 * (badges.js, driven by `cpsb.status`).
 * @param {import('../../../scripts/app.js').LGraphNode} node
 * @param {import('./api.js').CpsbImageRef} ref
 * @param {{handoffId?: string, sourceRef?: import('./api.js').CpsbImageRef | null}} [context]
 * @returns {boolean}
 */
function pasteToWidget(node, ref, context) {
  const widget = findImageWidget(node)
  if (!widget) return false
  widget.value = buildWidgetValue(ref)
  try {
    widget.callback?.(widget.value)
  } catch (error) {
    api.warn('image widget callback threw while pasting back a Photoshop edit', error)
  }
  refreshNodePreview(node, ref, context)
  return true
}

/**
 * @returns {[number, number]} Last known graph-space cursor position, or the
 * origin if unavailable — used only when the origin node no longer exists.
 */
function getFallbackPosition() {
  const mouse = app.canvas?.graph_mouse
  if (Array.isArray(mouse) && mouse.length === 2) return [mouse[0], mouse[1]]
  return [0, 0]
}

/**
 * Creates an unconnected `LoadImage` node near `originNode` (or at a
 * fallback position if the origin no longer exists), pre-populated with the
 * edit. Opt-in only — called from the "[Add as node]" toast action here and
 * reused by `gallery.js`'s "Add as node" card action.
 * @param {import('../../../scripts/app.js').LGraphNode | null} originNode
 * @param {import('./api.js').CpsbImageRef} ref
 */
export function addLoadImageNodeNear(originNode, ref) {
  const graph = app.graph
  const LiteGraph = window.LiteGraph
  if (!graph) {
    ui.showToast({ severity: 'error', summary: 'Could not add node', detail: 'No active graph.' })
    return
  }
  if (!LiteGraph || typeof LiteGraph.createNode !== 'function') {
    api.warn('window.LiteGraph.createNode is unavailable on this frontend — cannot add a node')
    ui.showToast({
      severity: 'error',
      summary: 'Could not add node',
      detail: 'This frontend version does not expose LiteGraph.createNode.'
    })
    return
  }
  const newNode = LiteGraph.createNode('LoadImage')
  if (!newNode) {
    ui.showToast({
      severity: 'error',
      summary: 'Could not add node',
      detail: '"LoadImage" node type is not registered.'
    })
    return
  }
  const [baseX, baseY] = originNode?.pos ?? getFallbackPosition()
  const offsetX = originNode?.size?.[0] ?? 200
  newNode.pos = [baseX + offsetX + 40, baseY]
  graph.add(newNode)

  const widget = findImageWidget(newNode)
  if (widget) {
    widget.value = buildWidgetValue(ref)
    try {
      widget.callback?.(widget.value)
    } catch (error) {
      api.warn('LoadImage widget callback threw for the newly added node', error)
    }
  }
  graph.setDirtyCanvas(true, true)
  app.canvas?.selectNode?.(newNode)
}

/** Exact `mode` widget value that opts a bridge node into live re-runs (PROTOCOL.md §6). */
const BRIDGE_MODE_RERUN = 'Re-run on every save'

/**
 * The one `on_save` COMBO / `trigger_policy` value that lets a Load PSD
 * save queue the workflow (PROTOCOL.md §6b). Kept in sync BY HAND with
 * `cpsb.load_psd.OnSaveMode.RERUN` and `cpsb.handoff.TriggerPolicy`; a
 * Python test reads this file as text and fails if the string drifts.
 */
const LOAD_PSD_TRIGGER_RERUN = 'Re-run workflow'

/**
 * Queues the workflow after an edit arrives, but ONLY when the node that
 * opened Photoshop has its own control saying so (PROTOCOL.md §5; owner
 * rule 2026-11-24). There is no global switch.
 *
 * - `load_psd`: the node's `on_save` widget, as persisted on the handoff at
 *   open time and echoed in `payload.trigger_policy`. Queues only for
 *   "Re-run workflow". ("Ignore (do nothing)" never reaches here at all:
 *   the server does not ingest the save.)
 * - `bridge_node` (Edit in Photoshop, Annotate for Edit, Compose Layers to
 *   PSD): the node's `mode` widget. Queues only for "Re-run on every save".
 *   In a blocking mode the arriving edit is delivered downstream inside the
 *   run finishing at this very moment, so queueing again would run the whole
 *   workflow (and its SaveImage nodes) twice per save.
 * - everything else never queues: `load_image` (a right-click "Open in
 *   Photoshop" on a regular image node — the edit lands on the node's
 *   widget and waits for the user to queue), `terminal_output`, and
 *   `manual_send`. None of those nodes has a control to ask.
 *
 * Uses the documented `app.queuePrompt` overload (`number, batchCount = 1`);
 * `0` means "append normally".
 * @param {import('./api.js').CpsbOriginKind} originKind
 * @param {import('../../../scripts/app.js').LGraphNode | null} node - The
 * origin node when it still exists (needed to read a bridge's mode widget;
 * a deleted bridge node simply never re-queues).
 * @param {string} [triggerPolicy] - `payload.trigger_policy` from the
 * triggering `cpsb.updated` event — only consulted for a `load_psd` origin.
 */
function maybeAutoQueue(originKind, node, triggerPolicy) {
  if (originKind === 'load_psd') {
    if (triggerPolicy !== LOAD_PSD_TRIGGER_RERUN) return
  } else if (originKind === 'bridge_node') {
    const mode = node?.widgets?.find((w) => w.name === 'mode')?.value
    if (mode !== BRIDGE_MODE_RERUN) return
  } else {
    return
  }
  app.queuePrompt(0).catch((error) => {
    api.warn('auto-queue after Photoshop edit failed', error)
  })
}

/**
 * Resolves the handoff context an incoming edit needs for batch-slot
 * matching: the handoff id plus the original source image ref from the
 * client-side cache (seeded well before any edit can arrive, since the
 * handoff was created by an earlier `/cpsb/open`).
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 * @returns {{handoffId: string, sourceRef: import('./api.js').CpsbImageRef | null}}
 */
function handoffContext(payload) {
  const meta = state.getHandoffById(payload.handoff_id)
  return { handoffId: payload.handoff_id, sourceRef: meta?.source ?? null }
}

/**
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 */
function handleLoadImageOrBridge(payload) {
  const node = getNodeByIdFlexible(payload.origin_node_id)
  const ref = { filename: payload.filename, subfolder: payload.subfolder, type: payload.type }

  if (!node) {
    // PLAN.md §6: node deleted while editing — degrade to the terminal-output
    // toast so the edit is never silently lost (it also stays in the gallery
    // regardless).
    handleMissingNode(ref)
    return
  }

  const pasted = pasteToWidget(node, ref, handoffContext(payload))
  if (!pasted) {
    api.debugLog(
      `no image widget found on node ${payload.origin_node_id} for origin_kind ` +
        `"${payload.origin_kind}" — relying on cpsb.status for the badge`
    )
  }
  maybeAutoQueue(payload.origin_kind, node, payload.trigger_policy)
}

/**
 * @param {import('./api.js').CpsbImageRef} ref
 */
function handleMissingNode(ref) {
  ui.showActionToast({
    summary: 'Edit received — original node no longer exists',
    detail: 'The node this edit belongs to was removed from the workflow.',
    actionLabel: 'Add as node',
    onAction: () => addLoadImageNodeNear(null, ref)
  })
}

/**
 * The toast for an edit that lands on no node's input.
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 * @param {import('../../../scripts/app.js').LGraphNode | null} node - Where
 * "Add as node" puts the new node, when there is an origin node.
 */
function announceEdit(payload, node) {
  const ref = { filename: payload.filename, subfolder: payload.subfolder, type: payload.type }
  ui.showActionToast({
    summary: 'Edit received from Photoshop',
    detail: payload.sibling_output
      ? `Also saved as ${payload.sibling_output.filename} in the output folder.`
      : 'It is in the Photoshop Edits gallery.',
    actionLabel: 'Add as node',
    onAction: () => addLoadImageNodeNear(node, ref)
  })
}

/**
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 */
function handleTerminalOutput(payload) {
  const node = getNodeByIdFlexible(payload.origin_node_id)
  const ref = { filename: payload.filename, subfolder: payload.subfolder, type: payload.type }

  if (!node) {
    handleMissingNode(ref)
    return
  }

  refreshNodePreview(node, ref, { ...handoffContext(payload), keepNewer: true })

  announceEdit(payload, node)
  // No auto-queue for terminal_output: nothing re-executable changed, and
  // the opt-in added node is unconnected by construction (PLAN.md §3).
}

/**
 * Handles a `load_psd`-origin edit (PROTOCOL.md §5/§6b). Deliberately does
 * NOT call {@link pasteToWidget}: "paste-back never rewrites the node's
 * file widget — the edit is consumed by the node's own execute()/
 * IS_CHANGED" — the `psd` COMBO widget must keep pointing at the ORIGINAL
 * uploaded file, since that is what `source_hash` on the handoff was
 * computed from (PROTOCOL.md §2/§6b); the Load PSD node's own backend
 * execute() is what swaps in the latest edit, keyed off the same handoff.
 *
 * The preview refresh and toast are both purely cosmetic, unlike
 * {@link handleLoadImageOrBridge}'s widget update: since the widget's
 * displayed filename never changes for this origin, there is no other
 * textual cue that an edit actually arrived (badges.js's "Edited" pill is
 * the only other one, and it is easy to miss if the node isn't in view) —
 * so both exist purely to make the round trip legible, and neither is
 * required for correctness (the node's next execute() picks up the edit
 * regardless of whether either one ran).
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 */
function handleLoadPsd(payload) {
  const node = getNodeByIdFlexible(payload.origin_node_id)
  const ref = { filename: payload.filename, subfolder: payload.subfolder, type: payload.type }

  if (!node) {
    // Same graceful degrade as the other origins (PLAN.md §6): the edit
    // still lives in the gallery even if the node that started it is gone.
    handleMissingNode(ref)
    return
  }

  refreshNodePreview(node, ref, handoffContext(payload))

  ui.showToast({
    severity: 'info',
    summary: 'Edit received from Photoshop',
    detail: 'This Load PSD node will use it on the next queue.'
  })

  maybeAutoQueue(payload.origin_kind, node, payload.trigger_policy)
}

/**
 * An edit arrived for a handoff of a workflow other than the open one: its
 * node id may collide with an unrelated node here, so touch nothing and do
 * not queue. The edit is already in the gallery.
 * @param {import('./api.js').CpsbHandoffMeta} meta
 */
function handleOtherWorkflow(meta) {
  ui.showToast({
    severity: 'info',
    summary: 'Edit received for another workflow',
    detail:
      `The edit for workflow "${meta.workflow_name}" is waiting in the Photoshop Edits ` +
      'gallery. Open that workflow to use it.'
  })
}

/**
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 */
function handleUpdated(payload) {
  if (payload.origin_kind === 'manual_send') {
    // A Photoshop-initiated push ("Send to ComfyUI", 2026-07-23) NEVER had a
    // graph node — its origin_node_id is the synthesized `ps-push:...`
    // sentinel. Without this branch it fell through to
    // handleLoadImageOrBridge's missing-node path, whose toast claims "the
    // node this edit belongs to was removed from the workflow" — factually
    // wrong for a card that never had one. Same Add-as-node affordance,
    // accurate words.
    ui.showActionToast({
      summary: 'Sent from Photoshop',
      detail: 'Added to the Photoshop Edits gallery — add it to the workflow from there, or right here.',
      actionLabel: 'Add as node',
      onAction: () =>
        addLoadImageNodeNear(null, {
          filename: payload.filename,
          subfolder: payload.subfolder,
          type: payload.type
        })
    })
    return
  }
  if (payload.origin_kind === 'asset') {
    // Opened from the assets panel or a viewer: no node, in any workflow.
    announceEdit(payload, null)
    return
  }
  // The one place that decides whether this edit may touch the open graph.
  // An unknown handoff (status cache not loaded yet, e.g. at startup) is not
  // "allowed": the emitting server knows it, so one /cpsb/status fetch
  // resolves it; still unknown after that -> touch nothing.
  const meta = state.getHandoffById(payload.handoff_id)
  if (meta) {
    routeUpdated(payload, meta)
  } else {
    state.refresh().then(() => routeUpdated(payload, state.getHandoffById(payload.handoff_id)))
  }
}

/**
 * @param {import('./api.js').CpsbUpdatedEvent} payload
 * @param {import('./api.js').CpsbHandoffMeta | undefined} meta
 */
function routeUpdated(payload, meta) {
  if (!meta) {
    ui.showToast({
      severity: 'info',
      summary: 'Edit received',
      detail:
        'Could not tell which workflow this edit belongs to, so nothing was changed. ' +
        'It is waiting in the Photoshop Edits gallery.'
    })
    return
  }
  if (!state.workflowMatches(meta.workflow_name)) {
    handleOtherWorkflow(meta)
    return
  }
  if (payload.origin_kind === 'terminal_output') {
    handleTerminalOutput(payload)
    return
  }
  if (payload.origin_kind === 'load_psd') {
    handleLoadPsd(payload)
    return
  }
  handleLoadImageOrBridge(payload)
}

/**
 * Subscribes to `cpsb.updated`. Call once from `cpsb.js`'s `setup()`.
 */
export function init() {
  api.onUpdated(handleUpdated)
}

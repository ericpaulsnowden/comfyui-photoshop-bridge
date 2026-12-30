/**
 * web/cpsb/menu.js + open.js — which image(s) a node's Photoshop entry opens
 * (PROTOCOL.md §8). Real menu.js, open.js, state.js and image_refs.js; only
 * ComfyUI, the HTTP layer and the UI are stubs.
 *
 * The two ways ComfyUI draws a node differ in what `node.imgs` holds: the
 * classic canvas lists every image, Vue nodes list the one enlarged image, or
 * nothing while a batch is shown as a grid.
 */

import assert from 'node:assert/strict'
import test from 'node:test'

import { loadEsm } from './harness.mjs'

const file = (n, type = 'output') => ({ filename: `feed_${n}.png`, subfolder: 'ps', type })
const url = (ref) => `http://h/api/view?${new URLSearchParams(ref)}`
const img = (ref) => ({ src: url(ref) })

/**
 * @param {{vue?: boolean, node: object, output?: object[], handoffs?: object[],
 *   clicked?: object, conflicts?: string[]}} opts
 */
async function setup({ vue = false, node, output, handoffs = [], clicked = null, conflicts = [] }) {
  const calls = { opens: [], toasts: [], raised: 0 }
  class CpsbApiError extends Error {
    constructor(status) {
      super(`HTTP ${status}`)
      this.status = status
    }
  }
  const app = {
    nodeOutputs: output ? { [node.id]: { images: output } } : {},
    extensionManager: { workflow: { activeWorkflow: { filename: 'wf' } } }
  }
  const api = {
    CpsbApiError,
    onStatusChanged() {},
    onUpdated() {},
    onTier2Changed() {},
    getStatus: async () => ({ handoffs, tier1_available: true }),
    openHandoff: async (body) => {
      calls.opens.push(JSON.parse(JSON.stringify(body)))
      if (body.mode === 'new' && conflicts.includes(body.filename)) throw new CpsbApiError(409)
    },
    parseImageRef: (src) => {
      if (!src) return null
      const q = new URL(src).searchParams
      if (!q.get('filename')) return null
      return { filename: q.get('filename'), subfolder: q.get('subfolder'), type: q.get('type') }
    },
    editSubfolder: (meta) => `photoshop/${meta.handoff_id}`,
    errorMessage: (error) => error.message,
    warn() {},
    debugLog() {}
  }
  const ui = { showToast: (t) => calls.toasts.push(t), chooseDialog: async () => null }
  const window = { LiteGraph: { vueNodesMode: vue }, location: { hostname: 'localhost' } }
  const appModule = { app }
  const state = await loadEsm(
    'web/cpsb/state.js',
    { '../../../scripts/app.js': appModule, './api.js': api },
    { window }
  )
  await state.refresh()
  const open = await loadEsm(
    'web/cpsb/open.js',
    { './api.js': api, './state.js': state, './ui.js': ui },
    { window }
  )
  const menu = await loadEsm(
    'web/cpsb/menu.js',
    {
      '../../../scripts/app.js': appModule,
      './api.js': api,
      './compose.js': { isComposePsdNode: () => false },
      './image_refs.js': await loadEsm('web/cpsb/image_refs.js', {}, { URL }),
      './loadpsd.js': { isLoadPsdNode: () => false },
      './open.js': open,
      './open_media.js': {
        clickedImageIn: () => clicked,
        raiseNodeEntries: () => calls.raised++,
        unavailableReason: () => '',
        entryFor: () => ({ label: 'Open in Photoshop', disabled: false }),
        openAssets: (refs) => calls.opens.push({ assets: JSON.parse(JSON.stringify(refs)) })
      },
      './state.js': state,
      './ui.js': ui
    },
    { window }
  )
  const items = menu.getNodeMenuItems(node)
  const labels = Array.from(items, (item) => item.content)
  return { items, labels, calls }
}

const BATCH = [file(1), file(2), file(3)]

test('Vue nodes, batch shown as a grid: node.imgs is empty, the entries are still there', async () => {
  const { items, labels, calls } = await setup({ vue: true, node: { id: 2 }, output: BATCH })
  assert.deepEqual(labels, ['Open in Photoshop', 'Open all 3 in Photoshop'])
  await items[0].callback()
  assert.equal(calls.opens[0].filename, 'feed_1.png')
  assert.equal(calls.opens[0].origin_kind, 'terminal_output')
  assert.equal(calls.opens[0].origin_node_id, '2')
  assert.equal(calls.raised, 1)
})

test('Vue nodes: the image under the pointer wins', async () => {
  const { items, calls } = await setup({
    vue: true,
    node: { id: 2 },
    output: BATCH,
    clicked: file(3)
  })
  await items[0].callback()
  assert.equal(calls.opens[0].filename, 'feed_3.png')
})

test('Vue nodes, one of a batch enlarged: imageIndex counts the batch, node.imgs holds one', async () => {
  const { items, calls } = await setup({
    vue: true,
    node: {
      id: 2,
      imgs: [{ src: 'blob:http://h/1234', dataset: { fullSrc: url(file(2)) } }],
      imageIndex: 1
    },
    output: BATCH
  })
  await items[0].callback()
  assert.equal(calls.opens[0].filename, 'feed_2.png')
})

test('Vue nodes after a re-run: a leftover node.imgs does not reopen the old image', async () => {
  const { items, calls } = await setup({
    vue: true,
    node: { id: 2, imgs: [img(file(1))], imageIndex: 0 },
    output: [file(4)]
  })
  await items[0].callback()
  assert.equal(calls.opens[0].filename, 'feed_4.png')
})

test('classic canvas grid: the image under the pointer, not always the first', async () => {
  const { items, calls } = await setup({
    node: { id: 2, imgs: BATCH.map(img), imageIndex: null, overIndex: 1 },
    output: BATCH
  })
  await items[0].callback()
  assert.equal(calls.opens[0].filename, 'feed_2.png')
})

test('a node showing nothing gets no entry', async () => {
  const { items, calls } = await setup({ node: { id: 2 } })
  assert.equal(items.length, 0)
  assert.equal(calls.raised, 0)
})

test('an image shown on a subgraph node opens as an image without a node', async () => {
  const { items, calls } = await setup({ vue: true, node: { id: 9 }, clicked: file(1) })
  await items[0].callback()
  assert.deepEqual(calls.opens, [{ assets: [file(1)] }])
})

/** An edit in progress of image *n* of node 2. */
const handoff = (n, created_ts) => ({
  handoff_id: `h${n}`,
  origin_node_id: '2',
  origin_kind: 'terminal_output',
  workflow_name: 'wf',
  status: 'edited',
  created_ts,
  source: file(n)
})

test('each image of a batch finds its own edit, not the node\'s newest', async () => {
  const handoffs = [handoff(1, 1), handoff(2, 2)]
  const node = { id: 2 }
  const first = await setup({ vue: true, node, output: BATCH, handoffs, clicked: file(1) })
  assert.ok(first.items[0].has_submenu)
  await first.items[0].submenu.options[0].callback()
  assert.equal(first.calls.opens[0].mode, 'original')
  assert.equal(first.calls.opens[0].filename, 'feed_1.png')
  const third = await setup({ vue: true, node, output: BATCH, handoffs, clicked: file(3) })
  assert.ok(!third.items[0].has_submenu)
})

test('a node showing the returned edit still offers Edit Original, so layers survive', async () => {
  const edit = { filename: 'edit_001.png', subfolder: 'photoshop/h1', type: 'input' }
  const { items } = await setup({
    vue: true,
    node: { id: 2 },
    output: [edit],
    handoffs: [handoff(1, 1)]
  })
  assert.ok(items[0].has_submenu)
})

test('"Open all" opens every image, re-opening those already being edited', async () => {
  const { items, calls } = await setup({
    vue: true,
    node: { id: 2 },
    output: BATCH,
    conflicts: ['feed_2.png']
  })
  await items[1].callback()
  assert.deepEqual(
    calls.opens.map((body) => [body.filename, body.mode]),
    [
      ['feed_1.png', 'new'],
      ['feed_2.png', 'new'],
      ['feed_2.png', 'original'],
      ['feed_3.png', 'new']
    ]
  )
  assert.equal(calls.toasts[0].summary, 'Opening 3 of 3 images in Photoshop…')
})

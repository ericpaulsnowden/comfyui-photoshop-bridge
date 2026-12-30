/**
 * web/cpsb/open_media.js — the wording and the request bodies of "Open in
 * Photoshop" outside a node (PROTOCOL.md §8). The menus themselves need a
 * real page and are checked by hand.
 */

import assert from 'node:assert/strict'
import test from 'node:test'

import { loadEsm } from './harness.mjs'

async function setup({ connected = true, tier1 = true } = {}) {
  const calls = []
  const media = await loadEsm('web/cpsb/open_media.js', {
    './api.js': {},
    './image_refs.js': { refFromDragData() {}, refFromImage() {}, uniqueRefs() {} },
    './open.js': {
      MAX_BATCH_OPEN: 8,
      openInteractive: (body) => calls.push(['one', JSON.parse(JSON.stringify(body))]),
      openBatch: (bodies) => calls.push(['many', JSON.parse(JSON.stringify(bodies))])
    },
    './state.js': {
      getTierInfo: () => ({
        tier2Connected: connected,
        tier1Effective: tier1,
        tier1EffectiveReason: 'Photoshop not found'
      })
    },
    './ui.js': {}
  })
  return { media, calls }
}

test('the label says how many images open, and when that is not all of them', async () => {
  const { media } = await setup()
  assert.equal(media.entryFor(1, false).label, 'Open in Photoshop')
  assert.equal(media.entryFor(3, false).label, 'Open 3 images in Photoshop')
  assert.equal(media.entryFor(3, true).label, 'Open 3 images in view in Photoshop')
  assert.equal(media.entryFor(1, true).label, 'Open 1 image in view in Photoshop')
})

test('more than eight at once is refused, with the limit in the label', async () => {
  const { media } = await setup()
  assert.equal(media.entryFor(8, false).disabled, false)
  const { label, disabled } = media.entryFor(9, false)
  assert.equal(disabled, true)
  assert.match(label, /8 or fewer/)
})

test('either way of reaching Photoshop is enough; with neither, the entry says why', async () => {
  for (const [connected, tier1, disabled] of [
    [true, false, false],
    [false, true, false],
    [false, false, true]
  ]) {
    const { media } = await setup({ connected, tier1 })
    const entry = media.entryFor(1, false)
    assert.equal(entry.disabled, disabled)
    assert.equal(/Photoshop not found/.test(entry.label), disabled)
  }
})

test('assets open by file, with no node', async () => {
  const { media, calls } = await setup()
  const ref = { filename: 'a.png', subfolder: 'x', type: 'output' }
  const body = { ...ref, origin_kind: 'asset', mode: 'new' }
  await media.openAssets([ref])
  await media.openAssets([ref, ref])
  assert.deepEqual(calls, [
    ['one', body],
    ['many', [body, body]]
  ])
})

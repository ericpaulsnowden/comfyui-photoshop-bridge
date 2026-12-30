/**
 * web/cpsb/image_refs.js — which image a node, card or element shows
 * (PROTOCOL.md §8, "Images anywhere"). The real module, with nothing stubbed.
 */

import assert from 'node:assert/strict'
import test from 'node:test'

import { loadEsm } from './harness.mjs'

const refs = await loadEsm('web/cpsb/image_refs.js', {}, { URL })
/** Objects from inside the VM have another realm's prototype. */
const same = (actual, expected) => assert.deepEqual(JSON.parse(JSON.stringify(actual)), expected)

const FEED = { filename: 'a b#1.png', subfolder: 'run/x', type: 'output' }
const VIEW = 'http://h:8188/api/view?filename=a%20b%231.png&subfolder=run%2Fx&type=output'

test('a /view URL names the full file, whatever thumbnail parameters it carries', () => {
  same(refs.refFromUrl(VIEW), FEED)
  same(refs.refFromUrl(`${VIEW}&preview=webp;75&res=512&rand=0.3`), FEED)
})

test('URLs that name no image file are refused', () => {
  for (const url of [
    null,
    '',
    'blob:http://h/1234',
    'data:image/png;base64,AAAA',
    'http://h/api/assets/123/content',
    'http://h/cpsb/thumb/a1',
    'http://h/api/view?filename=clip.mp4&type=output',
    'http://h/api/view?filename=a.png&type=path'
  ]) {
    assert.equal(refs.refFromUrl(url), null, String(url))
  }
})

test('formats Pillow cannot read are not offered; PSDs are', () => {
  for (const filename of ['x.exr', 'x.hdr', 'x.svg', 'x.glb', 'x.mp4', 'x', undefined]) {
    assert.equal(refs.toImageRef({ filename }), null, String(filename))
  }
  assert.equal(refs.toImageRef({ filename: 'Poster.PSD', type: 'input' }).type, 'input')
})

test('an input listed among a job\'s outputs resolves to the input, by its URL', () => {
  same(
    refs.refFromAssetInfo({
      filename: 'photo.png',
      type: 'output', // ComfyUI's guess
      preview_url: 'http://h/api/view?filename=photo.png&type=input&subfolder='
    }),
    { filename: 'photo.png', subfolder: '', type: 'input' }
  )
})

test('assets served by id fall back to the named file', () => {
  same(
    refs.refFromAssetInfo({
      ...FEED,
      preview_url: 'http://h/api/assets/123/content'
    }),
    FEED
  )
})

test('a video card is not an image, even with an image for a poster', () => {
  const poster = 'http://h/api/view?filename=poster.png&type=temp'
  assert.equal(refs.refFromAssetInfo({ filename: 'clip.mp4', preview_url: poster }), null)
})

test('a node output lists its images once each, in order, without videos', () => {
  const image = (filename) => ({ filename, subfolder: '', type: 'temp' })
  same(
    refs.refsFromOutput({ images: [image('1.png'), image('c.mp4'), image('2.png'), image('1.png')] }),
    [image('1.png'), image('2.png')]
  )
  same(refs.refsFromOutput({ text: ['hi'] }), [])
  same(refs.refsFromOutput(undefined), [])
})

test('a node inside a subgraph has a scoped output key', () => {
  const root = {}
  root.rootGraph = root
  assert.equal(refs.nodeOutputKey({ id: 7, graph: root }), '7')
  assert.equal(refs.nodeOutputKey({ id: 7, graph: { id: 'sg', rootGraph: root } }), 'sg:7')
  assert.equal(refs.nodeOutputKey({ id: 7 }), '7')
})

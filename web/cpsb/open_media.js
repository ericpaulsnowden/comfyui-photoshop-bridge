/**
 * @file "Open in Photoshop" on every image ComfyUI shows outside a node
 * (PROTOCOL.md §8, "Images anywhere"), and the node entry's place at the top
 * of the node menu. The node entry itself is menu.js.
 *
 *   - the assets panel (Generated/Imported) and the job history: ComfyUI has
 *     no hook there, so the entry is added to its menu as it opens;
 *   - any other image (full-size viewer, asset details): a small menu of our
 *     own, only when nothing else handled the right-click. Shift + right-click
 *     still gives the browser's menu.
 *
 * Nothing here may throw into ComfyUI's own menus: if the markup it looks for
 * changes, the entry is missing and everything else keeps working.
 */

import * as api from './api.js'
import { refFromDragData, refFromImage, uniqueRefs } from './image_refs.js'
import * as open from './open.js'
import * as state from './state.js'
import * as ui from './ui.js'

/** Marks what this file added to the page. */
const INJECTED = 'data-cpsb-entry'
/** The sibling Premiere pack's mark: never copy its entry as a model. */
const SIBLING_INJECTED = 'data-cprb-send'

const CARD = '[data-asset-id], [data-job-id], [draggable="true"]'
const NODE = '[data-node-id]'
/** Our own gallery: its cards already have Open, which keeps the layers. */
const OWN_UI = '.cpsb-gallery-root'

/** How long to look for ComfyUI's menu after the click that opens it. */
const MENU_WATCH_MS = 600

/**
 * @returns {string} Why nothing can be opened right now, or `''`.
 */
export function unavailableReason() {
  const { tier1Effective, tier2Connected, tier1EffectiveReason } = state.getTierInfo()
  return tier1Effective || tier2Connected ? '' : tier1EffectiveReason
}

/**
 * @param {number} count - Images that would open.
 * @param {boolean} partial - Whether more are selected than the page holds.
 * @returns {{label: string, disabled: boolean}}
 */
export function entryFor(count, partial) {
  const reason = unavailableReason()
  if (reason) return { label: `Open in Photoshop (unavailable — ${reason})`, disabled: true }
  if (count > open.MAX_BATCH_OPEN) {
    return {
      label: `Open in Photoshop (select ${open.MAX_BATCH_OPEN} or fewer)`,
      disabled: true
    }
  }
  // The assets panel only keeps the cards near the visible ones on the page,
  // so part of a long selection can be out of reach: say so.
  if (partial) {
    return { label: `Open ${count} image${count > 1 ? 's' : ''} in view in Photoshop`, disabled: false }
  }
  return {
    label: count > 1 ? `Open ${count} images in Photoshop` : 'Open in Photoshop',
    disabled: false
  }
}

/**
 * Opens images that no node stands behind. The server keys each one by its
 * file (`origin_kind: "asset"`, PROTOCOL.md §2).
 * @param {import('./api.js').CpsbImageRef[]} refs
 * @returns {Promise<unknown>}
 */
export function openAssets(refs) {
  const bodies = refs.map((ref) => ({ ...ref, origin_kind: 'asset', mode: 'new' }))
  return bodies.length === 1 ? open.openInteractive(bodies[0]) : open.openBatch(bodies)
}

/* -------------------------- what was clicked --------------------------- */

/** The image under the pointer: beneath an overlay, or inside the button that
 * was clicked (a batch's thumbnails are buttons whose images ignore the
 * pointer, so no hit test finds them). */
function imageAt(event) {
  const { clientX: x, clientY: y, target } = event
  const hit = document.elementsFromPoint(x, y).find((el) => el instanceof HTMLImageElement)
  if (hit || !(target instanceof Element)) return hit ?? null
  const isUnder = (img) => {
    const { left, right, top, bottom } = img.getBoundingClientRect()
    return x >= left && x <= right && y >= top && y <= bottom
  }
  return [...target.querySelectorAll('img')].find(isUnder) ?? null
}

/** A video card shows a poster `<img>`, so an asset card is only ever read
 * through its drag data. */
function refFromCard(card) {
  return refFromDragData(card) || (card.hasAttribute('data-job-id')
    ? refFromImage(card.querySelector('img'))
    : null)
}

/** How many assets ComfyUI has selected, on the page or not. There is no
 * public way to ask, so this is 0 if a future version moves it. */
function selectedAssetCount() {
  try {
    const vue = document.getElementById('vue-app')?.__vue_app__
    const pinia = vue?.config.globalProperties.$pinia
    return pinia?._s.get('assetSelection')?.selectedCount || 0
  } catch {
    return 0
  }
}

/** A right-click on one of several selected cards means all of them, as it
 * does for ComfyUI's own entries. In the order shown. */
function refsFromCard(card) {
  if (card.dataset.selected !== 'true') return { refs: uniqueRefs([refFromCard(card)]) }
  const selected = document.querySelectorAll('[data-asset-id][data-selected="true"]')
  return {
    refs: uniqueRefs([...selected].map(refFromCard)),
    partial: selectedAssetCount() > selected.length
  }
}

let clickedInNode = null

/**
 * @param {{id: string | number}} node
 * @returns {import('./api.js').CpsbImageRef | null} The image that was
 * right-clicked inside *node*, when ComfyUI draws nodes as page elements.
 */
export function clickedImageIn(node) {
  return clickedInNode?.nodeId === String(node.id) ? clickedInNode.ref : null
}

/* ------------------------ ComfyUI's own menus -------------------------- */

/** Reka UI menus (current frontends) and PrimeVue ones (older frontends). */
function openMenu() {
  const menus = document.querySelectorAll(
    `[role="menu"][data-state="open"]:not([${INJECTED}]), .p-contextmenu`
  )
  return menus[menus.length - 1] ?? null
}

/** Closes ComfyUI's menu the way a click elsewhere on the page does. */
function dismissMenu() {
  for (const type of ['pointerdown', 'mousedown', 'click']) {
    document.body.dispatchEvent(new MouseEvent(type, { bubbles: true }))
  }
}

/** Relabels a copy of one of the menu's own entries, so it looks native. */
function relabel(entry, label) {
  const walker = document.createTreeWalker(entry, NodeFilter.SHOW_TEXT)
  let done = false
  while (walker.nextNode()) {
    if (!walker.currentNode.nodeValue.trim()) continue
    walker.currentNode.nodeValue = done ? '' : label
    done = true
  }
  const icon = entry.querySelector('i, .p-contextmenu-item-icon')
  if (icon) icon.className = 'cpsb-ps-icon'
}

/** Puts an entry of ours at the top of one of ComfyUI's menus. */
function addToMenu(menu, { label, disabled }, action) {
  const model = [...menu.querySelectorAll('[role="menuitem"]')].find(
    (el) =>
      !el.hasAttribute(SIBLING_INJECTED) &&
      !el.hasAttribute('data-disabled') &&
      el.getAttribute('aria-disabled') !== 'true' &&
      !el.hasAttribute('aria-haspopup')
  )
  if (!model) return
  const entry = model.cloneNode(true)
  for (const name of ['id', 'data-reka-collection-item', 'data-highlighted']) {
    entry.removeAttribute(name)
  }
  entry.setAttribute(INJECTED, '')
  entry.setAttribute('aria-label', label)
  relabel(entry, label)
  if (disabled) {
    entry.setAttribute('data-disabled', '')
    entry.setAttribute('aria-disabled', 'true')
  } else {
    entry.addEventListener('pointerenter', () => entry.setAttribute('data-highlighted', ''))
    entry.addEventListener('pointerleave', () => entry.removeAttribute('data-highlighted'))
  }
  entry.addEventListener('click', (event) => {
    event.preventDefault()
    event.stopPropagation()
    if (!disabled) action()
  })
  model.before(entry)
}

/** Shows our own entries first. They are ComfyUI's own elements, so only
 * their order on screen changes: clicks and submenus stay ComfyUI's. */
function moveToTop(menu) {
  const ours = [...menu.querySelectorAll('[role="menuitem"]')].filter((el) =>
    /^Open (all \d+ )?in Photoshop/.test(el.textContent.trim())
  )
  // Not the entry's own submenu, which can also hold "Open all N".
  if (!ours.some((el) => /^Open in /.test(el.textContent.trim()))) return
  if (ours.some((el) => el.parentElement !== menu)) return
  menu.setAttribute('data-cpsb-ordered', '')
  menu.style.display = 'flex'
  menu.style.flexDirection = 'column'
  for (const el of menu.children) el.style.flexShrink = '0'
  for (const el of ours) el.style.order = '-1'
}

let watchToken = 0

/** Runs `decorate` on the menu this click opens. The menu mounts a frame or
 * two later, and an old one may still be closing, so keep looking for a
 * moment. */
function watchForMenu(decorate) {
  const token = ++watchToken
  for (const stale of document.querySelectorAll(`[role="menuitem"][${INJECTED}]`)) stale.remove()
  if (!decorate) return
  const deadline = performance.now() + MENU_WATCH_MS
  const look = () => {
    if (token !== watchToken || performance.now() > deadline) return
    try {
      const menu = openMenu()
      if (menu && !menu.querySelector(`[${INJECTED}]`) && !menu.hasAttribute('data-cpsb-ordered')) {
        decorate(menu)
      }
    } catch (error) {
      api.warn('could not add the Photoshop entry to the menu', error)
      return
    }
    requestAnimationFrame(look)
  }
  requestAnimationFrame(look)
}

/** Called when menu.js has built node entries: ComfyUI lists them below
 * Delete, often out of view, so bring them to the top of the menu. */
export function raiseNodeEntries() {
  watchForMenu(moveToTop)
}

/** Capture phase: runs before ComfyUI opens its menu. */
function onPress(event) {
  try {
    const target = event.target
    if (!(target instanceof Element) || target.closest('[role="menu"]')) return
    if (event.type === 'contextmenu') clickedInNode = null
    const nodeEl = target.closest(NODE)
    if (nodeEl) {
      const ref = event.type === 'contextmenu' ? refFromImage(imageAt(event)) : null
      if (ref) clickedInNode = { nodeId: nodeEl.dataset.nodeId, ref }
      return
    }
    if (target.closest(OWN_UI)) return
    const card = target.closest(CARD)
    // A left click opens the same menu only from a card's "…" button.
    if (event.type === 'click' && !(card && target.closest('button'))) return
    const { refs, partial } = card ? refsFromCard(card) : { refs: [] }
    watchForMenu(
      refs.length
        ? (menu) =>
            addToMenu(menu, entryFor(refs.length, !!partial), () => {
              dismissMenu()
              void openAssets(refs)
            })
        : null
    )
  } catch (error) {
    api.warn('could not read the clicked image', error)
  }
}

/* ------------------------ images with no menu -------------------------- */

let ownMenu = null

function closeOwnMenu() {
  ownMenu?.remove()
  ownMenu = null
}

/** Puts the full-size picture on the clipboard, as the browser's entry would. */
async function copyImage(img) {
  try {
    const canvas = document.createElement('canvas')
    canvas.width = img.naturalWidth
    canvas.height = img.naturalHeight
    canvas.getContext('2d').drawImage(img, 0, 0)
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'))
    await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })])
  } catch (error) {
    ui.showToast({
      severity: 'error',
      summary: 'Could not copy the image',
      detail: api.errorMessage(error)
    })
  }
}

function openOwnMenu(event, img, ref) {
  closeOwnMenu()
  const item = (label, action, disabled = false) => {
    const button = ui.el('button', {
      className: 'cpsb-menu-item',
      text: label,
      attrs: { type: 'button', role: 'menuitem' },
      on: {
        click: (clickEvent) => {
          clickEvent.stopPropagation()
          closeOwnMenu()
          action()
        }
      }
    })
    button.disabled = disabled
    return button
  }
  const { label, disabled } = entryFor(1, false)
  const items = [item(label, () => void openAssets([ref]), disabled)]
  // The browser's own menu is not shown here, so keep the entries people use
  // it for. The clipboard only exists on https or localhost pages.
  if (navigator.clipboard?.write) items.push(item('Copy image', () => void copyImage(img)))
  items.push(
    item('Save image as…', () => {
      const link = document.createElement('a')
      link.href = api.viewUrl(ref)
      link.download = ref.filename
      link.click()
    })
  )
  const menu = ui.el('div', {
    className: 'cpsb-menu',
    attrs: { role: 'menu', [INJECTED]: '' },
    children: items
  })
  // Inside the dialog, or the dialog takes a click on the menu as a click
  // outside and closes; in the top layer, or the dialog's own transform or
  // clipping would misplace it.
  ;(img.closest('[role="dialog"]') ?? document.body).append(menu)
  if (menu.showPopover) {
    menu.popover = 'manual'
    menu.showPopover()
  }
  const { width, height } = menu.getBoundingClientRect()
  menu.style.left = `${Math.max(0, Math.min(event.clientX, innerWidth - width - 8))}px`
  menu.style.top = `${Math.max(0, Math.min(event.clientY, innerHeight - height - 8))}px`
  ownMenu = menu
  items.find((button) => !button.disabled)?.focus()
}

/** Bubble phase on window: only reached when nothing else took the click. */
function onUnhandledContextMenu(event) {
  try {
    if (event.defaultPrevented || event.shiftKey || openMenu()) return
    if (event.target instanceof Element && event.target.closest(OWN_UI)) return
    const img = imageAt(event)
    const ref = refFromImage(img)
    if (!ref) return
    event.preventDefault()
    openOwnMenu(event, img, ref)
  } catch (error) {
    api.warn('could not open the Photoshop menu', error)
  }
}

/**
 * Called once from cpsb.js's `setup()`.
 */
export function init() {
  ui.injectStyles()
  window.addEventListener('contextmenu', onPress, true)
  window.addEventListener('click', onPress, true)
  window.addEventListener('contextmenu', onUnhandledContextMenu)
  window.addEventListener(
    'pointerdown',
    (event) => {
      if (ownMenu && !ownMenu.contains(event.target)) closeOwnMenu()
    },
    true
  )
  window.addEventListener(
    'keydown',
    (event) => {
      if (!ownMenu || event.key !== 'Escape') return
      event.stopPropagation()
      closeOwnMenu()
    },
    true
  )
}

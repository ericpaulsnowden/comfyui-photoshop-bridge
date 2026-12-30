/**
 * @file Works out which image a node, card or element is showing, as
 * ComfyUI's own `{filename, subfolder, type}` reference (PROTOCOL.md §8,
 * "Images anywhere"). Import-free, so the tests load it as is.
 */

/**
 * What the server can open: anything Pillow reads, plus PSDs (opened with
 * their layers). HDR/EXR and SVG are left out: Pillow reads neither.
 */
export const IMAGE_EXTENSIONS = [
  '.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.tif', '.tiff', '.avif', '.psd', '.psb'
]

const TYPES = ['output', 'input', 'temp']

/** ComfyUI's drag payload for a card in the assets panel. */
const MIME_ASSET_INFO = 'application/x-comfy-asset-info'

/**
 * @param {{filename?: unknown, subfolder?: string, type?: string} | null | undefined} item
 * @returns {import('./api.js').CpsbImageRef | null} `null` when it is not an
 * image file the server can reach.
 */
export function toImageRef(item) {
  const filename = item?.filename
  if (typeof filename !== 'string') return null
  const lower = filename.toLowerCase()
  if (!IMAGE_EXTENSIONS.some((ext) => lower.endsWith(ext))) return null
  const type = item.type || 'output'
  if (!TYPES.includes(type)) return null
  return { filename, subfolder: item.subfolder || '', type }
}

/**
 * @param {string | null | undefined} url - A ComfyUI `/view` URL. Thumbnail
 * parameters on it do not matter: it still names the full file.
 * @returns {import('./api.js').CpsbImageRef | null}
 */
export function refFromUrl(url) {
  if (!url) return null
  try {
    const { pathname, searchParams } = new URL(url, 'http://comfy.invalid')
    if (!pathname.endsWith('/view')) return null
    return toImageRef(Object.fromEntries(searchParams))
  } catch {
    return null
  }
}

/**
 * @param {{currentSrc?: string, src?: string, dataset?: Record<string, string>} | null | undefined} img
 * An enlarged image of a batch has a `blob:` source; ComfyUI names its file
 * in `data-full-src`.
 * @returns {import('./api.js').CpsbImageRef | null}
 */
export function refFromImage(img) {
  return refFromUrl(img?.dataset?.fullSrc) || refFromUrl(img?.currentSrc) || refFromUrl(img?.src)
}

/**
 * @param {import('./api.js').CpsbImageRef | null | undefined} a
 * @param {import('./api.js').CpsbImageRef | null | undefined} b
 * @returns {boolean} Whether both name the same file.
 */
export function sameRef(a, b) {
  return (
    !!a &&
    !!b &&
    a.filename === b.filename &&
    (a.subfolder || '') === (b.subfolder || '') &&
    (a.type || '') === (b.type || '')
  )
}

/**
 * @param {(import('./api.js').CpsbImageRef | null | undefined)[]} refs
 * @returns {import('./api.js').CpsbImageRef[]} Without blanks or repeats.
 */
export function uniqueRefs(refs) {
  return refs.filter((ref, i) => ref && refs.findIndex((other) => sameRef(ref, other)) === i)
}

/**
 * @param {{id: string | number, graph?: any}} node
 * @returns {string} The node's key in `app.nodeOutputs`: its id, or
 * `<subgraph id>:<node id>` inside a subgraph.
 */
export function nodeOutputKey(node) {
  const graph = node.graph
  const inSubgraph = !!graph?.rootGraph && graph.rootGraph !== graph
  return inSubgraph ? `${graph.id}:${node.id}` : String(node.id)
}

/**
 * Every image in a node's output, in order.
 * @param {{images?: unknown} | null | undefined} output
 * @returns {import('./api.js').CpsbImageRef[]}
 */
export function refsFromOutput(output) {
  return Array.isArray(output?.images) ? uniqueRefs(output.images.map(toImageRef)) : []
}

/**
 * The image in ComfyUI's drag payload. The URL is what the card shows; the
 * payload's `type` field is a guess that calls an input listed among a job's
 * outputs an output, so it only decides when the URL names no file.
 * @param {{preview_url?: string, media_kind?: string} & Record<string, any>} info
 * @returns {import('./api.js').CpsbImageRef | null}
 */
export function refFromAssetInfo(info) {
  const named = toImageRef(info)
  // A video or 3D card's preview_url is a poster, not the card's own file.
  return named && (refFromUrl(info.preview_url) || named)
}

/**
 * The image a draggable card stands for, read from the data the card itself
 * puts on a drag: ComfyUI's one contract naming the FILE rather than a
 * thumbnail, and the same in the grid and the list.
 * @param {Element} card
 * @returns {import('./api.js').CpsbImageRef | null}
 */
export function refFromDragData(card) {
  try {
    const dataTransfer = new DataTransfer()
    card.dispatchEvent(new DragEvent('dragstart', { dataTransfer, cancelable: true }))
    const info = dataTransfer.getData(MIME_ASSET_INFO)
    return info ? refFromAssetInfo(JSON.parse(info)) : null
  } catch {
    return null
  }
}

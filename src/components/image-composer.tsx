import { useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent, type Ref } from "react"
import { ArrowUpRight, Copy, Crop, Download, ExternalLink, ImagePlus, MousePointer2, Pencil, Redo2, Square, Type, Undo2 } from "lucide-react"
import { galleryJpeg } from "@/gallery-jpeg"
import { adjustImageArea, areaBetween, boundedImagePoint } from "@/image-area"
import { drawImageMark, extendImageStroke, isCompleteImageStroke, type ImageMark, type ImageStroke, type MarkupTool } from "@/image-markup"
import { useInterfaceLanguage } from "@/interface-language"
import type { ScreenArea } from "@/portable-capture"
import { Button } from "./ui/button"

type Point = { x: number; y: number }
type Size = { width: number; height: number }
type ImageLayer = Point & Size & { kind: "image"; id: number; label: string; image: ImageBitmap }
type Layer = ImageLayer | (ImageMark & { id: number })
type Corner = "nw" | "ne" | "sw" | "se"
type Drag = { pointer: number; from: Point; layer: ImageLayer; corner?: Corner }
type Composition = { layers: Layer[]; crop?: ScreenArea }
type History = { past: Composition[]; current: Composition; future: Composition[] }
type ImageSource = { label: string; read: () => Promise<Blob> }
type Props = {
  base: Blob
  sources: (ImageSource & { id: string })[]
  busy: boolean
  openLabel?: string
  escapeRef: Ref<() => boolean>
  onBack: () => void
  onAttach?: (render: () => Promise<Blob>) => void
  onExport: (action: "copy" | "save" | "open", render: () => Promise<Blob>) => void
}

const MAX_LAYERS = 10
const MAX_MARKS = 100
const MAX_HISTORY = 24
const NATIVE_PNG_LIMIT = 5 * 512 * 1024
const corners = ["nw", "ne", "sw", "se"] as const
const markTools = [
  { kind: "pen", label: "Pen", icon: Pencil },
  { kind: "arrow", label: "Arrow", icon: ArrowUpRight },
  { kind: "rectangle", label: "Rectangle", icon: Square },
  { kind: "text", label: "Text", icon: Type },
] as const
const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(max, value))

async function decode(blob: Blob) {
  if (!blob.type.startsWith("image/") || blob.size > 30 * 1024 * 1024)
    throw new Error("Choose a supported image smaller than 30 MB.")
  const bitmap = await createImageBitmap(blob)
  const fit = 1600 / Math.max(bitmap.width, bitmap.height)
  if (fit >= 1) return bitmap
  try {
    return await createImageBitmap(bitmap, {
      resizeWidth: Math.max(1, Math.round(bitmap.width * fit)),
      resizeHeight: Math.max(1, Math.round(bitmap.height * fit)), resizeQuality: "high",
    })
  } finally {
    bitmap.close()
  }
}

function placed(image: ImageBitmap, canvas: Size, index: number, at?: Point) {
  const fit = Math.min(canvas.width * .7 / image.width, canvas.height * .7 / image.height)
  const scale = Math.min(fit, Math.max(1, Math.min(canvas.width, canvas.height) * .08 / Math.max(image.width, image.height)))
  const width = image.width * scale, height = image.height * scale
  const offset = Math.min(canvas.width, canvas.height) * .025 * index
  return {
    x: clamp((at?.x ?? canvas.width / 2 + offset) - width / 2, 0, canvas.width - width),
    y: clamp((at?.y ?? canvas.height / 2 + offset) - height / 2, 0, canvas.height - height),
    width, height,
  }
}

function moved(layer: ImageLayer, x: number, y: number, canvas: Size): ImageLayer {
  const keepX = Math.min(layer.width, canvas.width / 24)
  const keepY = Math.min(layer.height, canvas.height / 24)
  return { ...layer,
    x: clamp(layer.x + x, keepX - layer.width, canvas.width - keepX),
    y: clamp(layer.y + y, keepY - layer.height, canvas.height - keepY),
  }
}

function resized(layer: ImageLayer, corner: Corner, x: number, y: number, canvas: Size): ImageLayer {
  const left = corner.endsWith("w"), top = corner.startsWith("n")
  // Project the drag onto the layer's diagonal so resizing preserves aspect ratio.
  const width = layer.width, height = layer.height
  const delta = ((left ? -x : x) * width + (top ? -y : y) * height) / (width ** 2 + height ** 2)
  const largest = Math.max(width, height), edge = Math.min(canvas.width, canvas.height)
  const factor = clamp(1 + delta, Math.min(1, edge / 28 / largest),
    Math.max(1, Math.min(canvas.width * 2 / width, canvas.height * 2 / height)))
  return moved({ ...layer,
    x: layer.x + (left ? width * (1 - factor) : 0),
    y: layer.y + (top ? height * (1 - factor) : 0),
    width: width * factor, height: height * factor,
  }, 0, 0, canvas)
}

async function exportPng(source: HTMLCanvasElement, crop?: ScreenArea) {
  if (crop) {
    const cropped = document.createElement("canvas")
    cropped.width = crop.width
    cropped.height = crop.height
    const context = cropped.getContext("2d")
    if (!context) throw new Error("Could not prepare the image.")
    context.drawImage(source, crop.x, crop.y, crop.width, crop.height, 0, 0, crop.width, crop.height)
    source = cropped
  }
  let output = source
  // Use the canvas at full size when its lossless PNG fits all desktop transports.
  while (true) {
    const blob = await new Promise<Blob | null>(resolve => output.toBlob(resolve, "image/png"))
    if (!blob) throw new Error("Could not prepare the image.")
    if (blob.size <= NATIVE_PNG_LIMIT) return blob
    const smaller = document.createElement("canvas")
    smaller.width = Math.max(1, Math.floor(output.width * .8))
    smaller.height = Math.max(1, Math.floor(output.height * .8))
    const context = smaller.getContext("2d")
    if (!context) throw new Error("Could not prepare the image.")
    context.drawImage(source, 0, 0, smaller.width, smaller.height)
    output = smaller
  }
}

export default function ImageComposer({ base, sources, busy, openLabel, escapeRef, onBack, onAttach, onExport }: Props) {
  const { t } = useInterfaceLanguage()
  const [background, setBackground] = useState<ImageBitmap>()
  const [history, setHistory] = useState<History>({ past: [], current: { layers: [] }, future: [] })
  const [cropDraft, setCropDraft] = useState<ScreenArea>()
  const [tool, setTool] = useState<MarkupTool | "select">("select")
  const [markDraft, setMarkDraft] = useState<ImageStroke>()
  const [textDraft, setTextDraft] = useState<{ at: Point; text: string }>()
  const [selectedId, setSelectedId] = useState<number>()
  const [live, setLive] = useState<ImageLayer>()
  const [adding, setAdding] = useState(false)
  const [error, setError] = useState("")
  const canvas = useRef<HTMLCanvasElement>(null)
  const stage = useRef<HTMLDivElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const textInput = useRef<HTMLInputElement>(null)
  const drag = useRef<Drag>(null)
  const cropDrag = useRef<{ pointer: number; from: Point; before: ScreenArea }>(null)
  const markDrag = useRef<{ pointer: number; stroke: ImageStroke }>(null)
  const cropButton = useRef<HTMLButtonElement>(null)
  const nextId = useRef(1)
  const addingNow = useRef(false)
  const loaded = useRef(new Set<ImageBitmap>())
  const mounted = useRef(false)
  const { layers, crop } = history.current
  const imageCount = layers.filter(layer => layer.kind === "image").length
  const atMarkLimit = layers.length - imageCount >= MAX_MARKS
  const visibleCrop = cropDraft ?? crop
  const selected = live ?? layers.find(layer => layer.id === selectedId)
  const selectedImage = selected?.kind === "image" ? selected : undefined
  const editingText = textDraft !== undefined
  const locked = busy || adding || !!live || !!markDraft || editingText
  const editingLayers = !locked && !cropDraft

  useEffect(() => {
    mounted.current = true
    const images = loaded.current
    let cancelled = false
    void decode(base).then(image => {
      if (cancelled) { image.close(); return }
      images.add(image)
      setBackground(image)
    }).catch(() => { if (!cancelled) setError("Could not open this image.") })
    return () => {
      cancelled = true
      mounted.current = false
      for (const image of images) image.close()
      images.clear()
    }
  }, [base])

  useLayoutEffect(() => {
    const context = canvas.current?.getContext("2d")
    if (!background || !context) return
    context.clearRect(0, 0, background.width, background.height)
    context.drawImage(background, 0, 0)
    for (const layer of layers) {
      const display = live?.id === layer.id ? live : layer
      if (display.kind === "image") context.drawImage(display.image, display.x, display.y, display.width, display.height)
      else drawImageMark(context, display, background)
    }
    if (markDraft) drawImageMark(context, markDraft, background)
    if (textDraft?.text.trim()) drawImageMark(context, { kind: "text", ...textDraft }, background)
  }, [background, layers, live, markDraft, textDraft])

  useEffect(() => {
    if (background) stage.current?.focus({ preventScroll: true })
  }, [background])

  useEffect(() => {
    if (!background) return
    const retained = new Set([background])
    for (const step of [...history.past, history.current, ...history.future])
      for (const layer of step.layers) if (layer.kind === "image") retained.add(layer.image)
    for (const image of loaded.current) {
      if (retained.has(image)) continue
      image.close()
      loaded.current.delete(image)
    }
  }, [background, history])

  function commit(changes: Partial<Composition>) {
    setHistory(previous => ({ past: [...previous.past.slice(1 - MAX_HISTORY), previous.current],
      current: { ...previous.current, ...changes }, future: [] }))
  }

  function undo(redo = false) {
    setHistory(current => {
      if (redo) {
        const [next, ...future] = current.future
        return next ? { past: [...current.past, current.current], current: next, future } : current
      }
      const previous = current.past.at(-1)
      return previous ? { past: current.past.slice(0, -1), current: previous, future: [current.current, ...current.future] } : current
    })
  }

  async function add(items: ImageSource[], at?: Point) {
    if (!background || !editingLayers || addingNow.current || !items.length) return
    if (imageCount >= MAX_LAYERS) { setError("The composition can have up to ten images."); return }
    addingNow.current = true
    setAdding(true)
    const available = MAX_LAYERS - imageCount
    setError(items.length > available ? "The composition can have up to ten images." : "")
    const next = [...layers]
    const images = []
    try {
      for (const item of items.slice(0, available)) {
        try {
          const image = await decode(await item.read())
          if (!mounted.current) { image.close(); return }
          images.push(image)
          next.push({ kind: "image", id: nextId.current++, label: item.label, image, ...placed(image, background, imageCount + images.length - 1, at) })
        } catch (failure) {
          if (mounted.current) setError(failure instanceof Error ? failure.message : "Could not open this image.")
        }
      }
      if (images.length && mounted.current) {
        for (const image of images) loaded.current.add(image)
        commit({ layers: next })
        setSelectedId(next.at(-1)?.id)
        setTool("select")
      }
    } finally {
      if (!mounted.current) for (const image of images) image.close()
      addingNow.current = false
      if (mounted.current) setAdding(false)
    }
  }

  function addFiles(files: File[], at?: Point) {
    void add(files.map(file => ({ label: file.name || "Pasted image", read: async () => file })), at)
  }

  function pasteFromClipboard() {
    void add([{ label: "Pasted image", read: async () => {
      let contents
      try { contents = await navigator.clipboard.read() }
      catch { throw new Error("Use your paste shortcut to add an image.") }
      for (const item of contents) {
        const type = item.types.find(value => value.startsWith("image/"))
        if (type) return item.getType(type)
      }
      throw new Error("The clipboard has no image.")
    } }])
  }

  function point(clientX: number, clientY: number, host: HTMLElement): Point | undefined {
    const rect = host.getBoundingClientRect()
    if (!rect.width || !rect.height) return undefined
    return { x: (clientX - rect.left) * (background?.width ?? 1) / rect.width,
      y: (clientY - rect.top) * (background?.height ?? 1) / rect.height }
  }

  function startDrag(event: PointerEvent<HTMLDivElement>) {
    if (!background || locked || drag.current || cropDrag.current || markDrag.current || event.button !== 0) return
    const from = point(event.clientX, event.clientY, event.currentTarget)
    if (!from) return
    if (cropDraft) {
      event.preventDefault()
      event.currentTarget.focus({ preventScroll: true })
      event.currentTarget.setPointerCapture(event.pointerId)
      cropDrag.current = { pointer: event.pointerId, from: boundedImagePoint(from, background), before: cropDraft }
      return
    }
    if (tool !== "select") {
      if (atMarkLimit) return
      event.preventDefault()
      const at = boundedImagePoint(from, background)
      if (tool === "text") {
        setTextDraft({ at, text: "" })
        return
      }
      const stroke: ImageStroke = tool === "pen" ? { kind: "pen", points: [at] } : { kind: tool, from: at, to: at }
      event.currentTarget.focus({ preventScroll: true })
      event.currentTarget.setPointerCapture(event.pointerId)
      markDrag.current = { pointer: event.pointerId, stroke }
      setMarkDraft(stroke)
      return
    }
    const corner = (event.target as HTMLElement).dataset.corner as Corner | undefined
    const layer = corner ? selectedImage : layers.findLast((item): item is ImageLayer =>
      item.kind === "image" && from.x >= item.x && from.x <= item.x + item.width &&
      from.y >= item.y && from.y <= item.y + item.height)
    setSelectedId(layer?.id)
    if (!layer) return
    event.preventDefault()
    event.currentTarget.focus({ preventScroll: true })
    event.currentTarget.setPointerCapture(event.pointerId)
    drag.current = { pointer: event.pointerId, from, layer, corner }
    setLive(layer)
  }

  function dragTo(event: PointerEvent<HTMLDivElement>) {
    const current = drag.current
    if (!current || current.pointer !== event.pointerId || !background) return
    const at = point(event.clientX, event.clientY, event.currentTarget)
    if (!at) return
    const x = at.x - current.from.x, y = at.y - current.from.y
    return current.corner ? resized(current.layer, current.corner, x, y, background) : moved(current.layer, x, y, background)
  }

  function finishDrag(event: PointerEvent<HTMLDivElement>, cancel = false) {
    const mark = markDrag.current
    if (mark?.pointer === event.pointerId && background) {
      markDrag.current = null
      setMarkDraft(undefined)
      const at = cancel ? undefined : point(event.clientX, event.clientY, event.currentTarget)
      if (at) {
        const stroke = extendImageStroke(mark.stroke, boundedImagePoint(at, background))
        if (isCompleteImageStroke(stroke, background)) addMark(stroke)
      }
      return
    }
    const drawing = cropDrag.current
    if (drawing?.pointer === event.pointerId && background) {
      const at = cancel ? undefined : point(event.clientX, event.clientY, event.currentTarget)
      const area = at ? areaBetween(drawing.from, boundedImagePoint(at, background)) : drawing.before
      cropDrag.current = null
      setCropDraft(cancel || area.width < 2 || area.height < 2 ? drawing.before : area)
      return
    }
    const current = drag.current
    if (!current || current.pointer !== event.pointerId) return
    const next = cancel ? undefined : dragTo(event)
    if (next && (next.x !== current.layer.x || next.y !== current.layer.y
        || next.width !== current.layer.width || next.height !== current.layer.height)) {
      commit({ layers: layers.map(layer => layer.id === next.id ? next : layer) })
    }
    drag.current = null
    setLive(undefined)
  }

  function arrange(direction: number) {
    if (!selected) return
    const index = layers.indexOf(selected), to = index + direction
    if (to < 0 || to >= layers.length) return
    const next = [...layers]
    next.splice(index, 1)
    next.splice(to, 0, selected)
    commit({ layers: next })
  }

  function removeSelected() {
    if (!selected) return
    commit({ layers: layers.filter(layer => layer.id !== selected.id) })
  }

  function addMark(mark: ImageMark) {
    const id = nextId.current++
    commit({ layers: [...layers, { ...mark, id }] })
    setSelectedId(id)
  }

  function finishText(save: boolean) {
    if (save && textDraft?.text.trim()) addMark({ kind: "text", at: textDraft.at, text: textDraft.text.trim() })
    setTextDraft(undefined)
    stage.current?.focus({ preventScroll: true })
  }

  useEffect(() => {
    if (editingText) textInput.current?.focus()
  }, [editingText])

  function nudge(event: KeyboardEvent<HTMLDivElement>) {
    if (!background || locked || cropDrag.current) return
    if (cropDraft) {
      const adjusted = adjustImageArea(cropDraft, background, event.key, event.shiftKey)
      if (adjusted) {
        event.preventDefault()
        setCropDraft(adjusted)
      }
      return
    }
    if (tool === "text" && !atMarkLimit && event.key === "Enter") {
      event.preventDefault()
      setTextDraft({ at: { x: background.width / 2, y: background.height / 2 }, text: "" })
      return
    }
    if (!selected || tool !== "select") return
    const step = Math.min(background.width, background.height) / (event.shiftKey ? 28 : 150)
    const directions: Record<string, Point> = {
      ArrowUp: { x: 0, y: -step }, ArrowDown: { x: 0, y: step },
      ArrowLeft: { x: -step, y: 0 }, ArrowRight: { x: step, y: 0 },
    }
    if (event.key === "Delete" || event.key === "Backspace") {
      event.preventDefault()
      removeSelected()
      return
    }
    if (!selectedImage) return
    const direction = event.key.startsWith("Arrow") ? directions[event.key] : undefined
    const growth = event.key === "+" || event.key === "=" ? step : event.key === "-" ? -step : 0
    if (!direction && !growth) return
    event.preventDefault()
    const next = direction ? moved(selectedImage, direction.x, direction.y, background)
      : resized(selectedImage, "se", growth, growth, background)
    commit({ layers: layers.map(layer => layer.id === selected.id ? next : layer) })
  }

  function startCrop() {
    if (!background) return
    const width = Math.max(2, Math.floor(background.width / 2))
    const height = Math.max(2, Math.floor(background.height / 2))
    setTool("select")
    setCropDraft(crop ?? {
      x: Math.floor((background.width - width) / 2), y: Math.floor((background.height - height) / 2), width, height,
    })
    stage.current?.focus({ preventScroll: true })
  }

  function finishCrop(apply: boolean) {
    if (!background || !cropDraft || cropDrag.current) return
    if (apply) {
      const { x, y, width, height } = cropDraft
      const previous = crop ?? { x: 0, y: 0, width: background.width, height: background.height }
      if (x !== previous.x || y !== previous.y || width !== previous.width || height !== previous.height) {
        const full = width === background.width && height === background.height
        commit({ crop: full ? undefined : cropDraft })
      }
    }
    setCropDraft(undefined)
    cropButton.current?.focus({ preventScroll: true })
  }

  useImperativeHandle(escapeRef, () => () => {
    if (busy || addingNow.current) return true
    if (textDraft) {
      finishText(true)
      return true
    }
    if (cropDraft) {
      cropDrag.current = null
      finishCrop(false)
      return true
    }
    if (markDrag.current) {
      markDrag.current = null
      setMarkDraft(undefined)
      return true
    }
    if (drag.current) {
      drag.current = null
      setLive(undefined)
      return true
    }
    if (selected) {
      setSelectedId(undefined)
      return true
    }
    return false
  })

  const addDisabled = !background || !editingLayers || imageCount >= MAX_LAYERS
  const outputDisabled = !background || !editingLayers
  function exportImage(action: "copy" | "save" | "open") {
    const source = canvas.current
    if (source && editingLayers) onExport(action, () => exportPng(source, crop))
  }

  return <section className="image-composer" aria-label={t("Image composition")} onPaste={event => {
    const files = Array.from(event.clipboardData.files).filter(file => file.type.startsWith("image/"))
    if (files.length) { event.preventDefault(); addFiles(files) }
  }} onKeyDown={event => {
    if (!editingLayers || event.defaultPrevented || event.nativeEvent.isComposing ||
      !(event.metaKey || event.ctrlKey) || event.altKey) return
    const key = event.key.toLowerCase()
    if ((key === "c" || key === "s") && !event.shiftKey) {
      event.preventDefault()
      if (!event.repeat) exportImage(key === "c" ? "copy" : "save")
    } else if (key === "z") {
      event.preventDefault()
      undo(event.shiftKey)
    }
  }}>
    <div className="image-composer-tools">
      <input ref={input} type="file" accept="image/*" multiple hidden onChange={event => {
        addFiles(Array.from(event.target.files ?? []))
        event.target.value = ""
      }} />
      <Button size="sm" variant="outline" disabled={addDisabled} onClick={() => input.current?.click()}>
        <ImagePlus aria-hidden="true" />{t("Add image files…")}
      </Button>
      <Button size="sm" variant="ghost" disabled={addDisabled} onClick={pasteFromClipboard}>{t("Paste image")}</Button>
      {sources.length > 0 && <select aria-label={t("Add a session image")} value="" disabled={addDisabled} onChange={event => {
        const source = sources.find(item => item.id === event.target.value)
        if (source) void add([source])
      }}>
        <option value="">{t("Add a session image")}</option>
        {sources.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>}
      <Button ref={cropButton} size="sm" variant="outline" aria-pressed={!!cropDraft}
        disabled={locked || !background || background.width < 2 || background.height < 2}
        onClick={() => cropDraft ? finishCrop(false) : startCrop()}>
        <Crop aria-hidden="true" />{t("Crop")}
      </Button>
      <Button size="icon-sm" variant="ghost" aria-label={t("Undo")} disabled={!editingLayers || !history.past.length} onClick={() => undo()}>
        <Undo2 aria-hidden="true" />
      </Button>
      <Button size="icon-sm" variant="ghost" aria-label={t("Redo")} disabled={!editingLayers || !history.future.length} onClick={() => undo(true)}>
        <Redo2 aria-hidden="true" />
      </Button>
    </div>
    {background ? <>
      <div className="image-composer-tools" role="group" aria-label={t("Markup tools")}>
        <Button size="sm" variant={tool === "select" && !cropDraft ? "secondary" : "ghost"}
          aria-pressed={tool === "select" && !cropDraft} disabled={!editingLayers} onClick={() => {
            setTool("select")
            stage.current?.focus({ preventScroll: true })
          }}>
          <MousePointer2 aria-hidden="true" />{t("Select")}
        </Button>
        {markTools.map(({ kind, label, icon: Icon }) => <Button key={kind} size="sm" variant={tool === kind ? "secondary" : "ghost"}
          aria-pressed={tool === kind} disabled={!editingLayers || atMarkLimit}
          onClick={() => {
            setTool(kind)
            stage.current?.focus({ preventScroll: true })
          }}>
          <Icon aria-hidden="true" />{t(label)}
        </Button>)}
      </div>
      <span className="sr-only" id="image-composer-keyboard">
        {cropDraft ? t("Drag to select a crop. Use the arrow keys to move it, or hold Shift to resize.")
          : tool === "text" ? t("Click the image to place text, or press Enter to place it in the center.")
          : tool === "select" ? t("Use the arrow keys to move the selected image, plus and minus to resize, and Delete to remove a layer.")
          : t("Drag on the image to draw.")}
      </span>
      <div ref={stage} className={cropDraft || (tool !== "select" && !atMarkLimit) ? "image-composer-stage is-marking" : "image-composer-stage"}
        tabIndex={0} role="group" aria-label={t("Composition canvas")}
        aria-describedby="image-composer-keyboard"
        style={{ width: 'min(100%, ' + 55 * background.width / background.height + 'vh)' }}
        onKeyDown={nudge} onPointerDown={startDrag} onPointerMove={event => {
          const drawing = cropDrag.current
          if (drawing?.pointer === event.pointerId) {
            const at = point(event.clientX, event.clientY, event.currentTarget)
            if (at) setCropDraft(areaBetween(drawing.from, boundedImagePoint(at, background)))
            return
          }
          const mark = markDrag.current
          if (mark?.pointer === event.pointerId) {
            const at = point(event.clientX, event.clientY, event.currentTarget)
            if (at) {
              mark.stroke = extendImageStroke(mark.stroke, boundedImagePoint(at, background))
              setMarkDraft(mark.stroke)
            }
            return
          }
          const next = dragTo(event)
          if (next) setLive(next)
        }} onPointerUp={event => finishDrag(event)} onPointerCancel={event => finishDrag(event, true)}
        onLostPointerCapture={event => finishDrag(event, true)}
        onDragOver={event => { if (event.dataTransfer.types.includes("Files")) event.preventDefault() }}
        onDrop={event => {
          event.preventDefault()
          addFiles(Array.from(event.dataTransfer.files), point(event.clientX, event.clientY, event.currentTarget))
        }}>
        <canvas ref={canvas} width={background.width} height={background.height} role="img" aria-label={t("Composition preview")} />
        {visibleCrop && <div className="screen-area-selection" aria-hidden="true" style={{
          left: visibleCrop.x / background.width * 100 + "%", top: visibleCrop.y / background.height * 100 + "%",
          width: visibleCrop.width / background.width * 100 + "%", height: visibleCrop.height / background.height * 100 + "%",
        }} />}
        {selectedImage && !cropDraft && tool === "select" && <div className="image-composer-selection" style={{
          left: selectedImage.x / background.width * 100 + "%", top: selectedImage.y / background.height * 100 + "%",
          width: selectedImage.width / background.width * 100 + "%", height: selectedImage.height / background.height * 100 + "%",
        }}>
          {corners.map(corner => <span key={corner} data-corner={corner} aria-hidden="true" />)}
        </div>}
      </div>
    </> : !error && <p role="status">{t("Opening image…")}</p>}
    {background && cropDraft ? <div className="image-composer-tools">
      <span className="screen-area-size">{cropDraft.width} × {cropDraft.height} px</span>
      <Button size="sm" variant="ghost" disabled={locked} onClick={() => {
        if (cropDrag.current) return
        setCropDraft({ x: 0, y: 0, width: background.width, height: background.height })
        stage.current?.focus({ preventScroll: true })
      }}>{t("Reset crop")}</Button>
      <Button size="sm" variant="outline" disabled={locked} onClick={() => finishCrop(false)}>{t("Cancel crop")}</Button>
      <Button size="sm" disabled={locked || cropDraft.width < 2 || cropDraft.height < 2}
        onClick={() => finishCrop(true)}>{t("Apply crop")}</Button>
    </div> : textDraft ? <form className="image-composer-tools image-composer-text" onSubmit={event => {
      event.preventDefault()
      if (!busy) finishText(true)
    }}>
      <input ref={textInput} type="text" aria-label={t("Text label")} dir="auto" value={textDraft.text} maxLength={120}
        placeholder={t("Text label")} disabled={busy} onChange={event => setTextDraft({ ...textDraft, text: event.target.value })} />
      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={() => finishText(false)}>{t("Cancel")}</Button>
      <Button type="submit" size="sm" disabled={busy || !textDraft.text.trim()}>{t("Add text")}</Button>
    </form> : !!layers.length && <div className="image-composer-tools">
      <select aria-label={t("Selected layer")} value={selected?.id ?? ""} disabled={locked} onChange={event => {
        setSelectedId(Number(event.target.value) || undefined)
        setTool("select")
      }}>
        <option value="">{t("Select a layer")}</option>
        {layers.map(layer => <option key={layer.id} value={layer.id}>{layer.kind === "image" ? layer.label
          : layer.kind === "text" ? layer.text : t(markTools.find(tool => tool.kind === layer.kind)?.label ?? "")}</option>)}
      </select>
      <Button size="sm" variant="ghost" disabled={locked || !selected || layers.at(-1) === selected} onClick={() => arrange(1)}>{t("Move forward")}</Button>
      <Button size="sm" variant="ghost" disabled={locked || !selected || layers[0] === selected} onClick={() => arrange(-1)}>{t("Move backward")}</Button>
      <Button size="sm" variant="ghost" disabled={locked || !selected} onClick={removeSelected}>{t("Remove layer")}</Button>
    </div>}
    {adding && <p className="session-image-message" role="status">{t("Adding images…")}</p>}
    {error && <p className="session-image-message" role="alert">{t(error)}</p>}
    <div className="session-image-viewer-actions">
      {onAttach && <Button size="sm" disabled={outputDisabled} onClick={() => {
        const source = canvas.current
        if (source && editingLayers) onAttach(() => galleryJpeg(source, crop))
      }}><ImagePlus aria-hidden="true" />{t("Add to Images")}</Button>}
      <Button size="sm" variant="outline" aria-keyshortcuts="Meta+C Control+C"
        disabled={outputDisabled} onClick={() => exportImage("copy")}><Copy aria-hidden="true" />{t("Copy image")}</Button>
      <Button size="sm" variant="outline" aria-keyshortcuts="Meta+S Control+S"
        disabled={outputDisabled} onClick={() => exportImage("save")}><Download aria-hidden="true" />{t("Save image…")}</Button>
      {openLabel && <Button size="sm" variant="outline" disabled={outputDisabled} onClick={() => exportImage("open")}><ExternalLink aria-hidden="true" />{openLabel}</Button>}
      <Button size="sm" variant="ghost" className="session-image-remove" disabled={locked} onClick={onBack}>{t("Back to image")}</Button>
    </div>
  </section>
}

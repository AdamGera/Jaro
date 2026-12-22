import { lazy, Suspense, useEffect, useEffectEvent, useRef, useState, type CSSProperties, type ReactNode } from "react"
import { AppWindow, ChevronDown, Copy, Crop, Download, ExternalLink, FolderOpen, Camera, Film, ImagePlus, Images, Layers, Maximize2, ScreenShare, Trash2, X } from "lucide-react"
import { ContextMenu, Dialog, DropdownMenu } from "radix-ui"
import { desktopBridge, type DesktopScreenshotSource, type WindowNavigation } from "@/desktop"
import { writeClipboardItem } from "@/clipboard"
import { galleryJpeg } from "@/gallery-jpeg"
import { useInterfaceLanguage } from "@/interface-language"
import { portableScreenTargets, type CaptureTarget, type ScreenArea } from "@/portable-capture"
import { clock } from "@/speaker-activity"
import type { SessionSummary } from "@/session-list"
import type { SavedSession } from "@/audio"
import { AnnotationAgentPicker, AnnotationDeliveryLog } from "./annotation-destinations"
import { Button } from "./ui/button"
import { ActionTooltip } from "./ui/tooltip"
import { ScreenAreaDialog } from "./screen-area-dialog"

type ImageAsset = { id: string; url: string; created?: number }
type Tile = ImageAsset & {
  label: string
  frame?: string
  crop?: { row: number; column: number; rows: number; columns: number }
  removable?: boolean
}
type ScreenshotSource = DesktopScreenshotSource | "picker"
type ImageAction = "copy" | "save" | "open" | "reveal"
type ScreenshotPreview = { target: CaptureTarget; file: File; url: string; width: number; height: number }
const screenshotOptions = [
  { source: "area", icon: Crop, label: "Capture area…" },
  { source: "window", icon: AppWindow, label: "Capture window…" },
  { source: "display", icon: ScreenShare, label: "Capture display…" },
  { source: "picker", icon: ScreenShare, label: "Capture screenshot…" },
] as const
const hasPortableScreenshots = document.documentElement.hasAttribute("data-jaro-screen-recording")
  || document.documentElement.hasAttribute("data-jaro-linux-audio")
const portableOpenCode = document.documentElement.getAttribute("data-jaro-opencode-handoff")
const portableDesktop = document.documentElement.hasAttribute("data-jaro-portable-workspace")
  && document.documentElement.hasAttribute("data-jaro-desktop-client")
const ImageComposer = lazy(() => import("./image-composer"))

async function jpeg(file: File, crop?: ScreenArea) {
  if (file.size > 30 * 1024 * 1024) throw new Error("Choose an image smaller than 30 MB.")
  const image = await createImageBitmap(file)
  try {
    return await galleryJpeg(image, crop)
  } finally {
    image.close()
  }
}

function TileImage({ tile }: { tile: Tile }) {
  if (!tile.crop) return <img src={tile.url} alt={tile.label} draggable={false} loading="lazy" decoding="async" />
  const { columns, rows, column, row } = tile.crop
  const style: CSSProperties = {
    backgroundImage: `url("${tile.url}")`, backgroundSize: `${100 * columns}% ${100 * rows}%`,
    backgroundPosition: `${columns === 1 ? 0 : column * 100 / (columns - 1)}% ${rows === 1 ? 0 : row * 100 / (rows - 1)}%`,
  }
  return <span aria-hidden="true" className="session-image-crop" style={style} />
}

function GalleryTile({ tile, busy, onPreview, onMenu, onMenuClose, children }: {
  tile: Tile
  busy: boolean
  onPreview: (trigger: HTMLButtonElement) => void
  onMenu: (trigger: HTMLButtonElement) => void
  onMenuClose: (event: Event) => void
  children: ReactNode
}) {
  const trigger = useRef<HTMLButtonElement>(null)
  return <ContextMenu.Root onOpenChange={open => {
    if (!open || !trigger.current) return
    trigger.current.focus({ preventScroll: true })
    onMenu(trigger.current)
  }}>
    <ContextMenu.Trigger asChild disabled={busy}>
      <button ref={trigger} className="session-image-tile" type="button"
        aria-label={tile.label} aria-keyshortcuts="Shift+F10 ContextMenu"
        onClick={event => { if (!busy) onPreview(event.currentTarget) }}
        onKeyDown={event => {
          if (busy || (event.key !== "ContextMenu" && !(event.shiftKey && event.key === "F10"))) return
          event.preventDefault()
          const button = event.currentTarget
          const { left, top, width, height } = button.getBoundingClientRect()
          button.dispatchEvent(new MouseEvent("contextmenu", {
            bubbles: true, cancelable: true, clientX: left + width / 2, clientY: top + height / 2,
          }))
        }}>
        <TileImage tile={tile} />
      </button>
    </ContextMenu.Trigger>
    <ContextMenu.Portal>
      <ContextMenu.Content className="session-image-menu" onCloseAutoFocus={onMenuClose}>
        {children}
      </ContextMenu.Content>
    </ContextMenu.Portal>
  </ContextMenu.Root>
}

async function imageBlob(tile: Tile, png: boolean) {
  const response = await fetch(tile.url, { cache: "no-store", signal: AbortSignal.timeout(15_000) })
  if (!response.ok) throw new Error("This image is no longer available.")
  const source = await response.blob()
  if (source.type !== "image/png" && source.type !== "image/jpeg") throw new Error("Could not open this image.")
  if (!tile.crop && (!png || source.type === "image/png")) return source
  const bitmap = await createImageBitmap(source)
  try {
    const { column, row, columns, rows } = tile.crop ?? { column: 0, row: 0, columns: 1, rows: 1 }
    const width = Math.floor(bitmap.width / columns), height = Math.floor(bitmap.height / rows)
    if (!width || !height) throw new Error("Could not open this image.")
    const canvas = document.createElement("canvas")
    canvas.width = width
    canvas.height = height
    const context = canvas.getContext("2d", { alpha: false })
    if (!context) throw new Error("Could not prepare the image.")
    context.drawImage(bitmap, column * width, row * height, width, height, 0, 0, width, height)
    return await new Promise<Blob>((resolve, reject) => canvas.toBlob(
      blob => blob ? resolve(blob) : reject(new Error("Could not prepare the image.")), "image/png"))
  } finally {
    bitmap.close()
  }
}

function encodedImage(blob: Blob) {
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error("Could not prepare the image."))
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] ?? "")
    reader.readAsDataURL(blob)
  })
}

type QuickAccess = {
  rows: SessionSummary[]; open: (id: string) => void; busy: boolean
  request?: WindowNavigation; handled?: () => void
}

export function SessionImages({ session, children, quick }: { children?: ReactNode } & (
  { session: SavedSession; quick?: never } | { session?: never; quick: QuickAccess }
)) {
  const { t, locale } = useInterfaceLanguage()
  const native = desktopBridge()
  const standalone = !session
  const owner = session?.id ?? "quick-access"
  const endpoint = session ? `/api/sessions/${owner}/images` : "/api/screenshots"
  const [visibleCount, setVisibleCount] = useState(12)
  const label = t(quick ? "New screenshot" : "Add images")
  const input = useRef<HTMLInputElement>(null)
  const previousTile = useRef<HTMLButtonElement | null>(null)
  const galleryToggle = useRef<HTMLButtonElement>(null)
  const openingViewerFromMenu = useRef(false)
  const composeButton = useRef<HTMLButtonElement>(null)
  const compositionEscape = useRef<() => boolean>(null)
  const [assets, setAssets] = useState<ImageAsset[]>([])
  const [screenshotRevision, setScreenshotRevision] = useState(0)
  useEffect(() => {
    if (!standalone || !native) return
    const refresh = () => setScreenshotRevision(value => value + 1)
    window.addEventListener("native-sdk:jard-screenshot", refresh)
    return () => window.removeEventListener("native-sdk:jard-screenshot", refresh)
  }, [standalone, native])
  const [loading, setLoading] = useState(true)
  const [expanded, setExpanded] = useState(!!quick)
  const [imageMenuOpen, setImageMenuOpen] = useState(false)
  const [viewer, setViewer] = useState<Tile>()
  const [viewerAction, setViewerAction] = useState<ImageAction | "compose" | "attach">()
  const [compositionBase, setCompositionBase] = useState<Blob>()
  const [compositionVersion, setCompositionVersion] = useState(0)
  const [viewerStatus, setViewerStatus] = useState("")
  const [viewerError, setViewerError] = useState("")
  const [error, setError] = useState("")
  const [status, setStatus] = useState("")
  const [mutating, setMutating] = useState(false)
  const [revision, setRevision] = useState(0)
  const [managed, setManaged] = useState<boolean>()
  const [screenshots, setScreenshots] = useState<ScreenshotSource[]>([])
  const [windowsPicker, setWindowsPicker] = useState(false)
  const [sourcePicker, setSourcePicker] = useState<{ source: DesktopScreenshotSource; targets: CaptureTarget[] }>()
  const [capturePreview, setCapturePreview] = useState<ScreenshotPreview>()
  const captureRequest = useRef<AbortController>(undefined)
  const complete = session ? session.status !== "processing" && !session.finalizationPending : !quick.busy
  const openCodeAllowed = native ? managed === false : portableOpenCode === "available"

  useEffect(() => {
    const controller = new AbortController()
    void fetch(endpoint, { cache: "no-store", signal: controller.signal }).then(async response => {
      if (!response.ok) throw new Error()
      const items = await response.json()
      if (!controller.signal.aborted) setAssets(items)
    }).catch(() => { if (!controller.signal.aborted) setError("Could not load the saved images.") })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [endpoint, screenshotRevision])

  useEffect(() => {
    if (hasPortableScreenshots) {
      const controller = new AbortController()
      void fetch("/api/portable/screenshots", { cache: "no-store", signal: controller.signal }).then(async response => {
        if (!response.ok) return
        const { targets, picker } = await response.json()
        if (!controller.signal.aborted && Array.isArray(targets)) {
          setScreenshots(screenshotOptions.map(option => option.source).filter(source => targets.includes(source)))
          setWindowsPicker(picker === "workspace")
        }
      }).catch(() => {})
      return () => controller.abort()
    }
    if (!native) return
    let active = true
    if (!standalone) void native.request("annotationRoutingPolicy").then(result => { if (active) setManaged(result.managed) })
      .catch(() => { if (active) setError("Could not check whether OpenCode is available.") })
    void native.request("annotation", { action: "status" }).then(result => {
      if (active) setScreenshots(!result.managed && result.enabled !== false ? ["area", "window", "display"] : [])
    }).catch(() => {})
    return () => { active = false }
  }, [native, standalone])

  useEffect(() => () => captureRequest.current?.abort(), [])
  const capturePreviewUrl = capturePreview?.url
  useEffect(() => () => { if (capturePreviewUrl) URL.revokeObjectURL(capturePreviewUrl) }, [capturePreviewUrl])

  const sheet = session?.annotation?.contactSheetUrl
  const frames = session?.annotation?.frames ?? []
  const savedFrames = new Set(session?.annotation?.keyframes)
  const columns = Math.min(2, frames.length)
  const rows = columns ? Math.ceil(frames.length / columns) : 0
  const stamp = new Intl.DateTimeFormat(locale, { dateStyle: "short", timeStyle: "short" })
  const tiles: Tile[] = [
    ...frames.flatMap<Tile>((seconds, index) => {
      const id = `frame-${index}`
      const label = `Screen capture at ${clock(seconds)}`
      if (savedFrames.has(index + 1)) {
        const frame = `frame-${String(index + 1).padStart(2, "0")}`
        return [{ id, label, frame, url: `/api/sessions/${owner}/annotation/${frame}` }]
      }
      if (!sheet) return []
      const column = index % columns
      const row = Math.floor(index / columns)
      return [{
        id, url: sheet, label,
        crop: { column, row, columns, rows },
      }]
    }),
    ...assets.map((asset, index) => ({ ...asset, label: asset.created ? t("Screenshot") + " · " + stamp.format(asset.created) : `Image ${index + 1}`, removable: true })),
  ]

  // Use one time-ordered strip. Movie cards link to the existing player and never fetch a movie.
  const history = quick ? [
    ...tiles.map(tile => ({ tile, created: tile.created ?? 0 })),
    ...quick.rows.map(movie => ({ movie, created: Date.parse(movie.created) })),
  ].sort((a, b) => b.created - a.created) : tiles.map(tile => ({ tile, created: 0 }))

  async function attach(body: ArrayBuffer, signal?: AbortSignal) {
    const response = await fetch(endpoint, { method: "POST", headers: { "Content-Type": "image/jpeg" }, body, signal })
    if (!response.ok) {
      const failure = await response.json().catch(() => ({}))
      throw new Error(failure.detail || "Could not save the image.")
    }
    const image: ImageAsset = await response.json()
    if (quick) setExpanded(true)
    setAssets(current => current.some(item => item.id === image.id) ? current : [...current, image])
  }

  async function add(files: File[]) {
    if (!files.length || mutating) return
    setMutating(true)
    setError("")
    setExpanded(true)
    try {
      for (const file of files) {
        const blob = await jpeg(file)
        await attach(await blob.arrayBuffer())
      }
    } catch (failure) {
      setError(failure instanceof Error && failure.message ? failure.message : "Could not add the images.")
    } finally {
      setMutating(false)
    }
  }

  const prefix = native ? "⌘⇧" : "Ctrl+Shift+"
  const direct = screenshots.includes("area") ? "area" : screenshots.includes("picker") ? "picker" : null
  const consumedRequest = useRef<string | undefined>(undefined)
  const handlePicker = useEffectEvent(() => {
    const request = quick?.request
    if (!request || consumedRequest.current === request.id || !complete || loading || !screenshots.length) return
    consumedRequest.current = request.id
    quick.handled?.()
    if (native || mutating || Date.now() >= (request.expiresAt ?? 0) ||
        document.querySelector('[role="dialog"],[role="alertdialog"]')) return
    if (request.screenshot === "direct" && direct) void capture(direct)
    else setImageMenuOpen(true)
  })
  useEffect(() => {
    if (!quick?.request || !complete || loading || !screenshots.length) return
    // Let the newly activated workspace paint before invoking the platform picker.
    const frame = requestAnimationFrame(() => handlePicker())
    return () => cancelAnimationFrame(frame)
  }, [quick?.request, complete, loading, screenshots])
  const captureShortcut = useEffectEvent((event: KeyboardEvent) => {
    if (!quick || !complete || loading || mutating || !screenshots.length || imageMenuOpen ||
        event.defaultPrevented || event.isComposing || event.repeat || event.altKey || !event.shiftKey ||
        !(native ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey) ||
        document.querySelector('[role="dialog"],[role="alertdialog"],[role="menu"]')) return
    if (event.code === "Digit1") {
      event.preventDefault()
      setImageMenuOpen(true)
    } else if (event.code === "Digit2" && direct) {
      event.preventDefault()
      void capture(direct)
    }
  })
  useEffect(() => {
    if (!standalone) return
    const onKey = (event: KeyboardEvent) => captureShortcut(event)
    window.addEventListener("keydown", onKey)
    return () => window.removeEventListener("keydown", onKey)
  }, [standalone])

  async function capture(source: ScreenshotSource) {
    if ((!native && !hasPortableScreenshots) || mutating) return
    setMutating(true)
    setError("")
    setStatus("")
    try {
      if (windowsPicker && source !== "picker") {
        const controller = captureRequest.current = new AbortController()
        const targets = await portableScreenTargets(source === "area" ? "display" : source, controller.signal)
        if (!controller.signal.aborted) setSourcePicker({ source, targets })
        return
      }
      if (native && source !== "picker") {
        const { jpeg } = await native.request("sessionScreenshot", { source })
        if (!jpeg) return
        const bytes = Uint8Array.from(atob(jpeg), character => character.charCodeAt(0))
        await attach(bytes.buffer)
      } else if (hasPortableScreenshots) {
        const response = await fetch(`/api/portable/screenshots?source=${source}`, { method: "POST" })
        if (response.status === 204) return
        if (!response.ok) {
          const failure = await response.json().catch(() => ({}))
          throw new Error(failure.detail || "Could not take a screenshot.")
        }
        const image = await response.blob()
        const normalized = await jpeg(new File([image], "screenshot", { type: image.type }))
        await attach(await normalized.arrayBuffer())
      }
      setExpanded(true)
      setStatus(t("Screenshot added."))
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not add the screenshot.")
    } finally { setMutating(false) }
  }

  async function captureFromWindows(source: DesktopScreenshotSource, target: CaptureTarget) {
    const controller = captureRequest.current = new AbortController()
    setMutating(true)
    setError("")
    try {
      const query = new URLSearchParams({ source: source === "area" ? "display" : source, target: target.id })
      const response = await fetch(`/api/portable/screenshots?${query}`, { method: "POST", signal: controller.signal })
      if (!response.ok) {
        const failure = await response.json().catch(() => ({}))
        throw new Error(typeof failure.detail === "string" ? failure.detail : "Could not take a screenshot.")
      }
      const bytes = await response.blob()
      const file = new File([bytes], "screenshot.jpg", { type: bytes.type })
      if (source === "area") {
        const bitmap = await createImageBitmap(file)
        const { width, height } = bitmap
        bitmap.close()
        if (controller.signal.aborted) return
        setCapturePreview({ target, file, url: URL.createObjectURL(file), width, height })
      } else {
        const normalized = await jpeg(file)
        await attach(await normalized.arrayBuffer(), controller.signal)
        setExpanded(true)
        setStatus(t("Screenshot added."))
      }
      setSourcePicker(undefined)
    } catch (failure) {
      if (!controller.signal.aborted)
        setError(failure instanceof Error ? failure.message : "Could not add the screenshot.")
    } finally { setMutating(false) }
  }

  async function attachScreenshotArea(crop: ScreenArea) {
    if (!capturePreview || mutating) return
    const controller = captureRequest.current = new AbortController()
    setMutating(true)
    setError("")
    try {
      const normalized = await jpeg(capturePreview.file, crop)
      await attach(await normalized.arrayBuffer(), controller.signal)
      setCapturePreview(undefined)
      setExpanded(true)
      setStatus(t("Screenshot added."))
    } catch (failure) {
      if (!controller.signal.aborted)
        setError(failure instanceof Error ? failure.message : "Could not add the screenshot.")
    } finally { setMutating(false) }
  }

  async function remove(tile: Tile, fromGallery = false) {
    if (quick && !window.confirm(t("Delete this screenshot from Quick Access?"))) return
    const reportError = fromGallery ? setError : setViewerError
    const trigger = previousTile.current
    setMutating(true)
    setError("")
    if (fromGallery) setStatus("")
    else setViewerError("")
    try {
      const response = await fetch(tile.url, { method: "DELETE" })
      if (!response.ok) throw new Error("Could not remove the image.")
      if (fromGallery && document.activeElement === trigger) galleryToggle.current?.focus()
      setAssets(current => current.filter(asset => asset.id !== tile.id))
      setViewer(undefined)
    } catch (failure) {
      reportError(t(failure instanceof Error ? failure.message : "Could not remove the image."))
    } finally {
      setMutating(false)
    }
  }

  function closeComposition() {
    setCompositionBase(undefined)
    setViewerError("")
    setViewerStatus("")
  }

  function openImage(tile: Tile) {
    setViewerError("")
    setViewerStatus("")
    setViewer(tile)
  }

  async function composeImage(tile: Tile) {
    setViewerAction("compose")
    setViewerError("")
    setViewerStatus("")
    try {
      setCompositionBase(await imageBlob(tile, false))
      setCompositionVersion(version => version + 1)
    } catch (failure) {
      setViewerError(t(failure instanceof Error ? failure.message : "Could not open this image."))
    } finally {
      setViewerAction(undefined)
    }
  }

  async function attachComposition(render: () => Promise<Blob>) {
    if (!complete || loading || viewerAction || mutating) return
    setViewerAction("attach")
    setViewerError("")
    setViewerStatus("")
    try {
      const image = await render()
      await attach(await image.arrayBuffer())
      closeComposition()
      setViewer(undefined)
      setExpanded(true)
      setStatus(t("Composition added to Images."))
    } catch (failure) {
      setViewerError(t(failure instanceof Error && failure.message ? failure.message : "Could not add the composition."))
    } finally {
      setViewerAction(undefined)
    }
  }

  async function exportImage(
    tile: Tile, action: ImageAction, { render, fromGallery }: { render?: () => Promise<Blob>; fromGallery?: boolean } = {},
  ) {
    const reportStatus = fromGallery ? setStatus : setViewerStatus
    const reportError = fromGallery ? setError : setViewerError
    setViewerAction(action)
    reportStatus("")
    reportError("")
    try {
      if (action === "copy") {
        if (typeof ClipboardItem === "undefined" || !navigator.clipboard?.write)
          throw new Error(t("Image copying is unavailable. You can save the image instead."))
        // Start the write before awaiting the image. WebKit checks user activation here.
        const png = render ? render() : imageBlob(tile, true)
        await writeClipboardItem("image/png", png)
        reportStatus(t("Copied image."))
      } else if (native || portableDesktop) {
        const image = render ? { composition: await encodedImage(await render()) }
          : tile.crop ? { crop: await encodedImage(await imageBlob(tile, true)) }
            : tile.frame ? { frame: tile.frame } : { imageId: tile.id }
        const parameters = action === "save" ? image : { ...image, action }
        let result: { saved?: boolean; opened?: boolean; revealed?: boolean; detail?: string } | null
        if (native) {
          result = await native.request("export", { id: session?.id ?? tile.id, kind: "session-image", ...(quick ? { screenshot: true } : {}), ...parameters })
        } else {
          const response = await fetch(`/api/portable/sessions/${session?.id ?? tile.id}/image-export`, {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(parameters),
          })
          result = await response.json().catch(() => null)
          if (!response.ok) throw new Error(typeof result?.detail === "string" ? result.detail : "")
        }
        if (result?.revealed) reportStatus(t("Image shown in its folder."))
        else if (result?.opened) reportStatus(t("Opened image."))
        else if (result?.saved) reportStatus(t("Saved image."))
      } else if (action === "save") {
        const blob = render ? await render() : await imageBlob(tile, false)
        const link = document.createElement("a")
        const url = URL.createObjectURL(blob)
        link.href = url
        link.download = render ? "Jaro composition.png" : blob.type === "image/png" ? "Jaro image.png" : "Jaro image.jpg"
        document.body.append(link)
        link.click()
        link.remove()
        // The browser may consume the URL asynchronously after dispatching the download.
        window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
      }
    } catch (failure) {
      const messages = { copy: "Could not copy the image.", save: "Could not save the image.",
        open: "Could not open the image in the system viewer.", reveal: "Could not show the image in its folder." }
      const message = t(failure instanceof Error && failure.message ? failure.message : messages[action])
      reportError(message)
    } finally {
      setViewerAction(undefined)
    }
  }

  return <section className={quick ? "session-images quick-access" : "session-images"} aria-label={t(quick ? "Quick Access" : "Session images")}>
    <div className="session-images-bar">
      <Button ref={galleryToggle} variant="ghost" size="sm" aria-controls={`images-${owner}`} aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>
        <Images aria-hidden="true" />{t(quick ? "Quick Access" : "Images")} <span className="session-images-count">{history.length}</span>
        <ChevronDown aria-hidden="true" className="session-images-chevron" />
      </Button>
      <div className="session-images-actions">
        {complete && <>
          <input ref={input} type="file" accept="image/*" multiple hidden onChange={event => {
            const files = Array.from(event.target.files ?? [])
            event.target.value = ""
            void add(files)
          }} />
          {screenshots.length > 0 ? <DropdownMenu.Root open={imageMenuOpen} onOpenChange={setImageMenuOpen}>
            <ActionTooltip label={quick ? label + " · " + prefix + "1" : label}>
              <DropdownMenu.Trigger asChild>
                <Button variant="outline" size={quick ? "sm" : "icon-sm"} aria-label={label}
                  aria-keyshortcuts={quick ? (native ? "Meta+Shift+1" : "Control+Shift+1") : undefined}
                  disabled={loading || mutating} onClick={event => {
                    // Accessibility can activate a button with a click that has no pointer or key event.
                    if (event.detail === 0) setImageMenuOpen(open => !open)
                  }}>{quick ? <><Camera aria-hidden="true" />{label}</> : <ImagePlus aria-hidden="true" />}</Button>
              </DropdownMenu.Trigger>
            </ActionTooltip>
            <DropdownMenu.Portal>
              <DropdownMenu.Content align="end" className="session-image-menu" sideOffset={5}>
                <DropdownMenu.Item onSelect={() => input.current?.click()}><ImagePlus aria-hidden="true" />{t("Choose image files…")}</DropdownMenu.Item>
                <DropdownMenu.Separator />
                {screenshotOptions.filter(({ source }) => screenshots.includes(source)).map(({ source, icon: Icon, label }) =>
                  <DropdownMenu.Item key={source} onSelect={() => void capture(source)}>
                    <Icon aria-hidden="true" />{t(label)}
                    {quick && source === direct && <kbd className="ms-auto ps-4 text-xs" aria-hidden="true">{prefix}2</kbd>}
                  </DropdownMenu.Item>)}
              </DropdownMenu.Content>
            </DropdownMenu.Portal>
          </DropdownMenu.Root> : <ActionTooltip label={t("Add images")}>
            <Button variant="outline" size="icon-sm" aria-label={t("Add images")}
              disabled={loading || mutating} onClick={() => input.current?.click()}><ImagePlus aria-hidden="true" /></Button>
          </ActionTooltip>}
        </>}
        {session && (native || portableOpenCode) && complete && <AnnotationAgentPicker native={native} id={session.id}
          annotation={!!session.annotation} disabled={mutating} allowOpenCode={openCodeAllowed}
          onChanged={(agent, message) => {
            setStatus(message ?? "")
            if (agent === "opencode") setRevision(value => value + 1)
          }} />}
      </div>
    </div>
    {!quick && !expanded && tiles[0] && <button className="session-images-preview" type="button"
      aria-label={t("Expand images")} onClick={() => setExpanded(true)}><TileImage tile={tiles[0]} /></button>}
    <div id={`images-${owner}`} hidden={!expanded}>
      {!!history.length && expanded && <div className="session-images-grid">
        {history.slice(0, quick ? visibleCount : history.length).map(item => {
          if ("movie" in item) return <button type="button" className="quick-movie" key={item.movie.id}
            disabled={quick?.busy} onClick={() => quick?.open(item.movie.id)} title={item.movie.name}>
            <Film aria-hidden="true" /><strong>{item.movie.name}</strong><span>{stamp.format(item.created)}</span>
          </button>
          const tile = item.tile
          return <GalleryTile key={tile.id} tile={tile} busy={!!viewerAction || mutating}
          onPreview={trigger => { previousTile.current = trigger; openImage(tile) }}
          onMenu={trigger => { previousTile.current = trigger }}
          onMenuClose={event => {
            if (openingViewerFromMenu.current) event.preventDefault()
            openingViewerFromMenu.current = false
          }}>
          <ContextMenu.Item onSelect={() => {
            openingViewerFromMenu.current = true
            openImage(tile)
          }}><Maximize2 aria-hidden="true" />{t("Preview image")}</ContextMenu.Item>
          <ContextMenu.Item onSelect={() => {
            openingViewerFromMenu.current = true
            openImage(tile)
            void composeImage(tile)
          }}><Layers aria-hidden="true" />{t("Compose image…")}</ContextMenu.Item>
          <ContextMenu.Item onSelect={() => void exportImage(tile, "copy", { fromGallery: true })}>
            <Copy aria-hidden="true" />{t("Copy image")}
          </ContextMenu.Item>
          <ContextMenu.Item onSelect={() => void exportImage(tile, "save", { fromGallery: true })}>
            <Download aria-hidden="true" />{t("Save image…")}
          </ContextMenu.Item>
          {(native || portableDesktop) && <ContextMenu.Item onSelect={() => void exportImage(tile, "open", { fromGallery: true })}>
            <ExternalLink aria-hidden="true" />{t(native ? "Open in Preview" : "Open in system viewer")}
          </ContextMenu.Item>}
          {(native || portableDesktop) && <ContextMenu.Item onSelect={() => void exportImage(tile, "reveal", { fromGallery: true })}>
            <FolderOpen aria-hidden="true" />{t(native ? "Show in Finder" : "Show in folder")}
          </ContextMenu.Item>}
          {tile.removable && <>
            <ContextMenu.Separator />
            <ContextMenu.Item onSelect={() => void remove(tile, true)}><Trash2 aria-hidden="true" />{t("Remove image")}</ContextMenu.Item>
          </>}
        </GalleryTile>
        })}
        {quick && history.length > visibleCount && <Button variant="ghost" size="sm"
          onClick={() => setVisibleCount(count => count + 12)}>{t("Show more")}</Button>}
      </div>}
      {!quick && expanded && !tiles.length && <p className="session-image-message">{t("No images attached.")}</p>}
    </div>
    {status && <p className="session-image-message" role="status">{status}</p>}
    {session && (managed || portableOpenCode === "managed") && <p className="session-image-message" role="status">{t("OpenCode processing is managed by your organization.")}</p>}
    {error && !sourcePicker && !capturePreview && <p className="session-image-message" role="alert">{error}</p>}
    {children}
    {(native || portableOpenCode) && session?.annotation && <AnnotationDeliveryLog native={native} id={session.id} revision={revision} remoteEnabled={openCodeAllowed} />}
    <Dialog.Root open={!!sourcePicker} onOpenChange={open => { if (!open && !mutating) setSourcePicker(undefined) }}>
      <Dialog.Portal>
        <Dialog.Overlay className="note-language-scrim" />
        <Dialog.Content className="note-language-confirm" onInteractOutside={event => event.preventDefault()}
          onEscapeKeyDown={event => { if (mutating) event.preventDefault() }}>
          <Dialog.Title>{sourcePicker?.source === "window" ? t("Choose a window to capture") : t("Choose a display to capture")}</Dialog.Title>
          <Dialog.Description>{quick ? t("Choose a source for the screenshot.") : sourcePicker?.source === "window" ? t("Choose the window to add to this session.")
            : t("You have three seconds to switch windows after choosing a display.")}</Dialog.Description>
          <div className="portable-screen-targets">
            {sourcePicker?.targets.map(target => <Button key={target.id} size="sm" variant="ghost" title={target.label} disabled={mutating}
              onClick={() => { if (sourcePicker) void captureFromWindows(sourcePicker.source, target) }}><span>{target.label}</span></Button>)}
            {!sourcePicker?.targets.length && <p role="status">{t("No sources are available.")}</p>}
          </div>
          {mutating && <p role="status">{t("Taking screenshot…")}</p>}
          {error && <p role="alert">{error}</p>}
          <div className="note-language-actions">
            <Button variant="ghost" size="sm" disabled={mutating} onClick={() => setSourcePicker(undefined)}>{t("Cancel")}</Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
    {capturePreview && <ScreenAreaDialog key={capturePreview.url} size={capturePreview} imageUrl={capturePreview.url} action="capture"
      pending={mutating} error={error} onCancel={() => { setCapturePreview(undefined); setError("") }}
      onRefresh={() => void captureFromWindows("area", capturePreview.target)} onConfirm={area => void attachScreenshotArea(area)} />}
    <Dialog.Root open={!!viewer} onOpenChange={open => {
      if (!open && !viewerAction && !mutating) { closeComposition(); setViewer(undefined) }
    }}>
      <Dialog.Portal>
        <Dialog.Overlay className="note-language-scrim" />
        <Dialog.Content className="note-language-confirm session-image-viewer" onEscapeKeyDown={event => {
          if (event.isComposing || compositionEscape.current?.()) event.preventDefault()
        }} onCloseAutoFocus={event => {
          event.preventDefault()
          const trigger = previousTile.current
          if (trigger?.isConnected) trigger.focus()
          else galleryToggle.current?.focus()
        }}>
          <div className="session-image-viewer-header">
            <Dialog.Title>{compositionBase ? t("Compose image") : viewer?.label}</Dialog.Title>
            <Dialog.Close asChild>
              <Button variant="ghost" size="icon-sm" aria-label={t(compositionBase ? "Close composition" : "Close image")}
                disabled={!!viewerAction || mutating}><X aria-hidden="true" /></Button>
            </Dialog.Close>
          </div>
          <Dialog.Description className="sr-only">{t(quick ? "Screenshot" : "Image from this session")}</Dialog.Description>
          {viewer && (compositionBase ? <Suspense fallback={<p role="status">{t("Opening image…")}</p>}>
            <ImageComposer key={compositionVersion} base={compositionBase} busy={!!viewerAction} escapeRef={compositionEscape} onBack={() => {
              closeComposition()
              window.requestAnimationFrame(() => composeButton.current?.focus())
            }}
              sources={tiles.filter(tile => tile.id !== viewer.id).map(tile => ({
                id: tile.id, label: tile.label, read: () => imageBlob(tile, false),
              }))}
              openLabel={native || portableDesktop ? t(native ? "Open in Preview" : "Open in system viewer") : undefined}
              onAttach={complete && !loading ? attachComposition : undefined}
              onExport={(action, render) => void exportImage(viewer, action, { render })} />
          </Suspense> : <>
            <TileImage tile={viewer} />
            <div className="session-image-viewer-actions" aria-busy={!!viewerAction || mutating}>
              <Button ref={composeButton} size="sm" variant="outline" disabled={!!viewerAction || mutating} onClick={() => void composeImage(viewer)}>
                <Layers aria-hidden="true" />{t("Compose image…")}
              </Button>
              <Button size="sm" variant="outline" disabled={!!viewerAction || mutating} onClick={() => void exportImage(viewer, "copy")}>
                <Copy aria-hidden="true" />{t("Copy image")}
              </Button>
              <Button size="sm" variant="outline" disabled={!!viewerAction || mutating} onClick={() => void exportImage(viewer, "save")}>
                <Download aria-hidden="true" />{t("Save image…")}
              </Button>
              {(native || portableDesktop) && <Button size="sm" variant="outline" disabled={!!viewerAction || mutating}
                onClick={() => void exportImage(viewer, "open")}>
                <ExternalLink aria-hidden="true" />{t(native ? "Open in Preview" : "Open in system viewer")}
              </Button>}
              {(native || portableDesktop) && <Button size="sm" variant="outline" disabled={!!viewerAction || mutating}
                onClick={() => void exportImage(viewer, "reveal")}>
                <FolderOpen aria-hidden="true" />{t(native ? "Show in Finder" : "Show in folder")}
              </Button>}
              {viewer.removable && <Button size="sm" variant="ghost" className="session-image-remove" disabled={!!viewerAction || mutating}
                onClick={() => void remove(viewer)}>{t("Remove image")}</Button>}
            </div>
          </>)}
          {viewerStatus && <p className="session-image-message" role="status">{viewerStatus}</p>}
          {viewerError && <p className="session-image-message" role="alert">{viewerError}</p>}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  </section>
}

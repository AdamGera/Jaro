import { useEffect, useRef, useState, type ReactNode } from "react"
import { AppWindow, Check, ChevronDown, Copy, Crop, FolderOpen, Scan, ScreenShare, Search, Smartphone, Square, Trash2, X, type LucideIcon } from "lucide-react"
import { AlertDialog, DropdownMenu } from "radix-ui"
import { canRevealPortableFile, type DesktopAnnotation, type DesktopAnnotationAction, type DesktopAnnotationSource, type DesktopBridge, type WindowNavigation } from "@/desktop"
import { copySavedAnnotation, revealSavedAnnotation } from "@/desktop-annotation"
import { meetingTimeFormat } from "@/desktop-meeting"
import { useInterfaceLanguage } from "@/interface-language"
import { useSessionList, type SessionSummary } from "@/session-list"
import { clock } from "@/speaker-activity"
import type { SystemDictationControls } from "@/system-dictation"
import { SessionImages } from "./session-images"
import { Button } from "./ui/button"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "./ui/tabs"

export type AnnotateWorkspaceOptions = {
  languages: string[]
  controls: SystemDictationControls
  allowConcurrentCapture: boolean
}

export type PortableAnnotateOptions = {
  headerAction: ReactNode
  phase: string
  shortcutLabel?: string
  savedKey: string
}

const captureSources: { source: DesktopAnnotationSource; icon: LucideIcon; title: string }[] = [
  { source: "display", icon: ScreenShare, title: "Display" },
  { source: "window", icon: AppWindow, title: "Window" },
  { source: "area", icon: Crop, title: "Area" },
  { source: "phone", icon: Smartphone, title: "iPhone or iPad" },
]

function midnight(date: Date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
}

export function AnnotateWorkspace({
  native,
  options,
  portable,
  busy,
  currentId,
  query,
  onQuery,
  onOpen,
  onTrash,
  settingsContent,
  screenshotRequest, onScreenshotHandled,
  tab: controlledTab,
  onTabChange,
}: {
  native?: DesktopBridge
  options?: AnnotateWorkspaceOptions
  portable?: PortableAnnotateOptions
  busy: boolean
  currentId?: string
  query: string
  onQuery: (query: string) => void
  onOpen: (id: string) => void
  onTrash: (row: SessionSummary, trigger: HTMLButtonElement) => void
  settingsContent?: ReactNode
  screenshotRequest?: WindowNavigation
  onScreenshotHandled?: () => void
  tab?: "annotations" | "settings"
  onTabChange?: (tab: "annotations" | "settings") => void
}) {
  const { t, locale, language } = useInterfaceLanguage()
  const [internalTab, setInternalTab] = useState<"annotations" | "settings">("annotations")
  const activeTab = settingsContent ? (controlledTab ?? internalTab) : "annotations"
  const setTab = (next: string) => {
    const value = next === "settings" ? "settings" : "annotations"
    setInternalTab(value)
    onTabChange?.(value)
  }

  const [annotation, setAnnotation] = useState<DesktopAnnotation>()
  const [pending, setPending] = useState(false)
  const [camera, setCamera] = useState(false)
  const [reduced, setReduced] = useState(false)
  const [hevc, setHevc] = useState(false)
  const [captureError, setCaptureError] = useState("")
  const [discarding, setDiscarding] = useState(false)
  const revision = useRef(0)

  useEffect(() => {
    if (!native) return
    let active = true
    const observed = revision.current
    void native.request("annotation", { action: "status" }).then(result => {
      if (active && observed === revision.current) setAnnotation(result)
    }).catch(() => {})
    const receive = (event: WindowEventMap["native-sdk:jard-annotation"]) => {
      revision.current++
      setAnnotation(event.detail)
      if (event.detail.phase !== "recording") setDiscarding(false)
    }
    window.addEventListener("native-sdk:jard-annotation", receive)
    return () => { active = false; window.removeEventListener("native-sdk:jard-annotation", receive) }
  }, [native])

  async function act(command: DesktopAnnotationAction) {
    if (!native || (command.action === "start" && annotation?.managed)) return
    setCaptureError("")
    setPending(true)
    const observed = revision.current
    try {
      const result = await native.request("annotation", command)
      if (observed === revision.current) setAnnotation(result)
    } catch (failure) {
      setCaptureError(failure instanceof Error ? failure.message : "Could not open screen annotation.")
    } finally {
      setPending(false)
    }
  }

  const list = useSessionList(
    activeTab === "annotations",
    query,
    [currentId, annotation?.phase, portable?.phase, portable?.savedKey].join(":"),
  )
  const rows = list.rows.filter(row => row.annotation)
  const [actionPending, setActionPending] = useState("")
  const [copied, setCopied] = useState("")
  const [actionNotice, setActionNotice] = useState("")
  const [actionError, setActionError] = useState("")

  const dateFormat = new Intl.DateTimeFormat(locale, { dateStyle: "medium" })
  const timeFormat = meetingTimeFormat(locale, language?.clock)
  const now = new Date()
  const today = midnight(now)
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime()
  const groups = new Map<number, SessionSummary[]>()
  const sorted = [...rows].sort((left, right) => Date.parse(right.created) - Date.parse(left.created))
  for (const row of sorted) {
    const day = midnight(new Date(row.created))
    const group = groups.get(day)
    if (group) group.push(row)
    else groups.set(day, [row])
  }

  async function copyAnnotation(row: SessionSummary) {
    setActionPending(row.id)
    setCopied("")
    setActionError("")
    setActionNotice("")
    try {
      const { includedImage } = await copySavedAnnotation(row.id, native)
      setCopied(row.id)
      setActionNotice(t(includedImage ? "Copied context and contact sheet for rich-text paste." : "Copied annotation context."))
    } catch (error) {
      setActionError(error instanceof Error ? error.message : t("Could not open the annotation."))
    } finally {
      setActionPending("")
    }
  }

  async function revealAnnotation(row: SessionSummary) {
    setActionPending(row.id)
    setActionError("")
    setActionNotice("")
    try {
      await revealSavedAnnotation(row.id, native)
    } catch (error) {
      setActionError(error instanceof Error ? error.message : t("Could not open the annotation."))
    } finally {
      setActionPending("")
    }
  }

  const choosing = annotation?.phase === "picking" || annotation?.phase === "selecting" || annotation?.phase === "starting"
  const finalizing = annotation?.phase === "saving" || annotation?.phase === "cancelling"
  const enabled = options?.controls.status?.annotationEnabled === undefined || !!options.controls.status.annotationEnabled
  const startDisabled = pending || (busy && !options?.allowConcurrentCapture) || !!annotation?.managed || options?.controls.status?.shortcutTarget === "annotate"
  const canCapture = Boolean(native && options && annotation?.phase && !annotation.managed && enabled)
  const notice = captureError || (!annotation?.busy && annotation?.message)
  const shortcutLabel = options?.controls.status?.annotateLabel || "⌥⇧S"

  const headerActions = native && annotation?.phase ? (
    annotation.busy ? <>
      <Button size="sm" variant="outline" disabled={pending || finalizing}
        onClick={() => void act({ action: choosing ? "cancel" : "stop" })}>
        {choosing ? <X aria-hidden="true" /> : <Square aria-hidden="true" />}
        {t(choosing ? "Cancel" : annotation.phase === "saving" ? "Saving…" : finalizing ? "Discarding…" : "Stop & Save")}
      </Button>
      {annotation.phase === "recording" && <Button size="sm" variant="ghost" disabled={pending}
        onClick={() => setDiscarding(true)}>{t("Discard…")}</Button>}
    </> : canCapture ? <DropdownMenu.Root onOpenChange={open => { if (!open) setCamera(false) }}>
      <DropdownMenu.Trigger asChild>
        <Button size="sm" variant="default" disabled={startDisabled}>
          <Scan aria-hidden="true" />
          {t("New annotation")}
          <ChevronDown aria-hidden="true" />
        </Button>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content align="end" className="session-image-menu" sideOffset={6}>
          {captureSources.map(({ source, icon: Icon, title }) => (
            <DropdownMenu.Item key={source} disabled={startDisabled}
              onSelect={() => void act({ action: "start", source, languages: options?.languages ?? [],
                ...(source === "phone" ? {} : { camera, fps: reduced ? 30 : 60, codec: hevc ? "hevc" : "h264" }) })}>
              <Icon aria-hidden="true" />
              {t(title)}
            </DropdownMenu.Item>
          ))}
          <DropdownMenu.Separator />
          <DropdownMenu.Label className="capture-options-label">{t("Screen recording")}</DropdownMenu.Label>
          {([
            ["Record camera for this take", camera, setCamera],
            ["Reduce to 30 fps", reduced, setReduced],
            ["Use HEVC instead of H.264", hevc, setHevc],
          ] as const).map(([label, checked, change]) =>
            <DropdownMenu.CheckboxItem key={label} checked={checked} onCheckedChange={change}
              onSelect={event => event.preventDefault()}>
              <span className="capture-option-mark"><DropdownMenu.ItemIndicator><Check /></DropdownMenu.ItemIndicator></span>
              {t(label)}
            </DropdownMenu.CheckboxItem>)}
          {camera && <DropdownMenu.Label className="capture-options-label" role="status">
            {t("Sharing the original also shares camera footage. Choose an overlay in Edit video.")}
          </DropdownMenu.Label>}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root> : null
  ) : portable?.headerAction ?? null

  return <Tabs value={activeTab} onValueChange={setTab} className="workspace-pane-shell">
    <header className="workspace-pane-header">
      <div className="workspace-pane-header-start">
        <h1 tabIndex={-1}>{t("Annotate")}</h1>
        {settingsContent && <TabsList className="workspace-pane-tabs" aria-label={t("Annotate")}>
          <TabsTrigger value="annotations">{t("Annotations")}</TabsTrigger>
          <TabsTrigger value="settings">{t("Settings")}</TabsTrigger>
        </TabsList>}
      </div>
      {headerActions && <div className="workspace-pane-header-end">{headerActions}</div>}
    </header>

    <div className="workspace-pane-body">
      <TabsContent value="annotations">
        <div className="meetings-workspace annotate-workspace">
          {notice && <p className={captureError || annotation?.phase === "error" ? "meeting-workspace-error" : "meeting-status"}
            role={captureError || annotation?.phase === "error" ? "alert" : "status"}>{t(notice)}</p>}
          {!!annotation?.recoverable && <div className="annotate-recovered-banner">
            <span>{t("Recovered recording")}</span>
            <Button size="sm" variant="outline" disabled={pending} onClick={() => void act({ action: "reveal" })}>
              {t("Show Recording in Finder")}
            </Button>
          </div>}
          {!query.trim() && enabled && !annotation?.managed && (native || portable) &&
            <SessionImages quick={{ rows: sorted, open: onOpen, busy: startDisabled || !!annotation?.busy,
              request: screenshotRequest, handled: onScreenshotHandled }} />}
          <label className="meeting-workspace-search">
            <Search aria-hidden="true" />
            <input type="search" aria-label={t("Search annotations")} placeholder={t("Search annotations…")} value={query}
              onChange={event => onQuery(event.target.value)} />
          </label>
          {actionError && <p className="meeting-workspace-error" role="alert">{actionError}</p>}
          {actionNotice && <span role="status" className="sr-only">{actionNotice}</span>}
          <div className="meeting-workspace-list" aria-busy={list.loading}>
            {list.error ? <p role="alert">{t(list.error)}{" "}
              <Button size="sm" variant="ghost" onClick={list.refresh}>{t("Retry")}</Button></p> :
              list.loading ? <p role="status">{t("Loading annotations…")}</p> :
              !rows.length ? <div className="annotate-empty-state" role="status">
                <p>{query.trim() ? t("No annotations match.") : t("No annotations yet.")}</p>
                {!query.trim() && native && enabled && !annotation?.managed && <p className="annotate-empty-hint">
                  {t("Press {shortcut} or start a new annotation above to record a screen with narration.", { shortcut: shortcutLabel })}
                </p>}
                {!query.trim() && !native && portable && <p className="annotate-empty-hint">
                  {portable.shortcutLabel
                    ? t("Press {shortcut} or start a new annotation above to record a screen with narration.", { shortcut: portable.shortcutLabel })
                    : t("Start a new annotation above to record a screen with narration.")}
                </p>}
              </div> : null}
            {Array.from(groups, ([day, items]) => <section key={day}>
              <h2>{day === today ? t("Today") : day === yesterday ? t("Yesterday") : dateFormat.format(day)}</h2>
              <ul>{items.map(row => {
                const status = row.finalizationPending ? "processing" : row.status
                const rowBusy = busy || status === "processing" || !!actionPending
                return <li key={row.id} className="meeting-workspace-row annotate-workspace-row" data-current={currentId === row.id}>
                  <button className="meeting-workspace-open" type="button" disabled={busy}
                    onClick={() => onOpen(row.id)}>
                    <strong dir="auto">{row.name}</strong>
                    <small>
                      {status !== "complete" && <span className="session-status-pill" data-status={status}>
                        {t(status === "processing" ? "Processing" : "Interrupted")}
                      </span>}
                      {[t("Annotation"), row.duration == null ? "" : clock(row.duration)].filter(Boolean).join(" · ")}
                    </small>
                  </button>
                  <time dateTime={row.created}>{timeFormat.format(new Date(row.created))}</time>
                  <div className="annotate-row-actions">
                    <Button size="icon-sm" variant="ghost" disabled={rowBusy} onClick={() => void copyAnnotation(row)}
                      aria-label={copied === row.id ? t("Copied") : t("Copy for Agent")} title={t("Copy for Agent")}>
                      {copied === row.id ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
                    </Button>
                    {(native || canRevealPortableFile) && <Button size="icon-sm" variant="ghost" disabled={rowBusy}
                      onClick={() => void revealAnnotation(row)}
                      aria-label={t(native ? "Show in Finder" : "Show in folder")} title={t(native ? "Show in Finder" : "Show in folder")}>
                      <FolderOpen aria-hidden="true" />
                    </Button>}
                    <Button size="icon-sm" variant="ghost" disabled={rowBusy} onClick={event => onTrash(row, event.currentTarget)}
                      aria-label={t("Move to Trash…")} title={t("Move to Trash")}><Trash2 aria-hidden="true" /></Button>
                  </div>
                </li>
              })}</ul>
            </section>)}
          </div>
        </div>
      </TabsContent>
      {settingsContent && <TabsContent value="settings" data-settings-page="annotate">
        {settingsContent}
      </TabsContent>}
    </div>

    <AlertDialog.Root open={discarding} onOpenChange={setDiscarding}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="note-language-scrim" />
        <AlertDialog.Content className="note-language-confirm">
          <AlertDialog.Title>{t("Discard this annotation?")}</AlertDialog.Title>
          <AlertDialog.Description>{t("The current recording and drawings will be deleted.")}</AlertDialog.Description>
          <div className="note-language-actions">
            <AlertDialog.Cancel asChild><Button variant="ghost" size="sm">{t("Keep recording")}</Button></AlertDialog.Cancel>
            <AlertDialog.Action asChild><Button variant="destructive" size="sm" onClick={() => void act({ action: "cancel" })}>{t("Discard")}</Button></AlertDialog.Action>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  </Tabs>
}

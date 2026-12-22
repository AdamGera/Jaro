import { useInterfaceLanguage } from "@/interface-language"
import { useCallback, useEffect, useEffectEvent, useRef, useState, type ReactNode } from "react"
import { flushSync } from "react-dom"
import { AlertDialog, Dialog, DropdownMenu, Tooltip } from "radix-ui"
import { ChevronDown, Ellipsis, FileAudio2, House, Mic, PanelLeft, Scan, Search, Settings, Trash2, UsersRound } from "lucide-react"
import { canRevealPortableFile, type DesktopBridge, type WindowNavigation } from "@/desktop"
import { copySavedAnnotation, revealSavedAnnotation } from "@/desktop-annotation"
import { readSession, type SavedSession } from "@/audio"
import { useSessionList, type SessionSummary } from "@/session-list"
import { isSessionIdentifier, writeSessionRoute } from "@/session-route"
import { flushWorkspaceDrafts, hasSessionDrafts, readWorkspacePreference, writeWorkspacePreference } from "@/workspace-drafts"
import { AnnotateWorkspace, type AnnotateWorkspaceOptions, type PortableAnnotateOptions } from "./annotate-workspace"
import { SessionSearch } from "./session-search"
import { MeetingsWorkspace, type MeetingWorkspaceOptions, type PortableMeetingControls } from "./meetings-workspace"
import { PortableCallBar, type PortableCallBarProps } from "./portable-call-controls"
import { revealSetting, SettingsSearch, SidebarSettingsSearch } from "./settings-search"
import { WhatsNewSettings, type HighlightDestination } from "./whats-new-settings"
import { Button } from "./ui/button"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "./ui/tabs"
import "@/sidebar.css"

const compactWindow = "(max-width: 800px)"
const scrollKeys = new Set(["PageUp", "PageDown", "Home", "End"])
const editingControl = "input, select, textarea, [contenteditable]:not([contenteditable=false]), [role=combobox], [role=listbox], [role=menu], [role=slider]"
const modalOverlay = '[role="dialog"][data-state="open"], [aria-modal="true"], [role="alertdialog"]'
const date = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" })
const settingsPages = [
  { id: "general", label: "General" },
  { id: "dictation", label: "Dictation" },
  { id: "meetings", label: "Meetings" },
  { id: "annotate", label: "Annotate" },
] as const
const highlightSettings = {
  sounds: { page: "dictation", anchor: "#dictation-sound-styles" },
  microphone: { page: "dictation", anchor: "#dictation-microphone" },
  updates: { page: "general", anchor: "#desktop-app-updates" },
} as const
type SettingsPage = (typeof settingsPages)[number]["id"]
type Pane = "settings" | "dictation" | "meetings" | "annotate"

function scrollablePane(target: Element | null, frame: HTMLElement) {
  for (let element = target; element && element !== frame; element = element.parentElement) {
    if (element instanceof HTMLElement && element.clientHeight > 0 && element.scrollHeight > element.clientHeight + 1
      && /^(auto|scroll)$/.test(getComputedStyle(element).overflowY)) return element
  }
}

function scrollWorkspace(event: KeyboardEvent, frame: HTMLElement, pointer: [number, number] | null) {
  if (event.defaultPrevented || event.isComposing || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
  const target = event.target
  if (!(target instanceof Element) || (target !== document.body && !frame.contains(target))
    || target.closest(editingControl) || document.querySelector(modalOverlay)) return

  const focusedPane = frame.contains(target) ? scrollablePane(target, frame) : undefined
  const hovered = !focusedPane && pointer ? document.elementFromPoint(...pointer) : null
  const pane = focusedPane ?? (hovered && frame.contains(hovered) ? scrollablePane(hovered, frame) : undefined)
  if (!pane) return
  event.preventDefault()
  if (event.key === "Home") pane.scrollTop = 0
  else if (event.key === "End") pane.scrollTop = pane.scrollHeight
  else pane.scrollTop += (event.key === "PageDown" ? 1 : -1) * Math.round(pane.clientHeight * 0.9)
}

function AnnotationRowActions({ name, disabled, pending, native, onCopy, onReveal, onTrash }: {
  name: string; disabled: boolean; pending: boolean; native: boolean
  onCopy: () => void; onReveal: () => void; onTrash: (trigger: HTMLButtonElement) => void
}) {
  const { t } = useInterfaceLanguage()
  const trigger = useRef<HTMLButtonElement>(null)
  const confirming = useRef(false)
  return <DropdownMenu.Root>
    <DropdownMenu.Trigger asChild>
      <button ref={trigger} type="button" className="sidebar-delete"
        aria-label={t("Actions for {name}", { name })} disabled={disabled}>
        <Ellipsis aria-hidden="true" />
      </button>
    </DropdownMenu.Trigger>
    <DropdownMenu.Portal>
      <DropdownMenu.Content align="end" className="annotation-row-menu" sideOffset={5}
        onCloseAutoFocus={event => {
          if (confirming.current) event.preventDefault()
          confirming.current = false
        }}>
        <DropdownMenu.Item disabled={pending} onSelect={onCopy}>{t("Copy for Agent")}</DropdownMenu.Item>
        {(native || canRevealPortableFile) && <DropdownMenu.Item disabled={pending} onSelect={onReveal}>
          {t(native ? "Show in Finder" : "Show in folder")}
        </DropdownMenu.Item>}
        <DropdownMenu.Separator />
        <DropdownMenu.Item disabled={pending} onSelect={() => {
          if (!trigger.current) return
          confirming.current = true
          onTrash(trigger.current)
        }}>{t("Move to Trash…")}</DropdownMenu.Item>
      </DropdownMenu.Content>
    </DropdownMenu.Portal>
  </DropdownMenu.Root>
}

type Props = {
  busy: boolean
  importing: boolean
  currentId?: string
  shownCaptureId?: string
  onShowLiveMeeting: () => void
  onOpenVocabulary?: (addTerm: boolean) => void
  onHome: () => void
  onSelect: (session: SavedSession) => void
  onDelete: (id: string) => void
  onSaveNotesBeforeArchive: () => Promise<boolean>
  settings?: Partial<Record<Exclude<SettingsPage, "dictation">, ReactNode>> & { dictation?: (visible: boolean, outputRequest?: string) => ReactNode }
  native?: DesktopBridge
  meetingOptions?: MeetingWorkspaceOptions
  portableMeeting?: PortableMeetingControls
  annotateOptions?: AnnotateWorkspaceOptions
  portableAnnotate?: PortableAnnotateOptions
  onImportMeeting?: (file?: File) => Promise<boolean>
  callBar?: PortableCallBarProps
  dictation?: (options: {
    settingsContent?: (visible: boolean) => ReactNode
    tab: "history" | "settings"
    onTabChange: (tab: "history" | "settings") => void
    navigationId?: string
  }) => ReactNode
  update?: ReactNode
  openUpdateSettings?: string
  onUpdateSettingsOpened?: (token: string) => void
  installedVersion?: string
  children: ReactNode
}

export function SessionLibrary({ busy, importing, currentId, shownCaptureId, onShowLiveMeeting, onOpenVocabulary, onHome, onSelect, onDelete, onSaveNotesBeforeArchive, settings, native, meetingOptions, portableMeeting, annotateOptions, portableAnnotate, onImportMeeting, callBar, dictation, update, openUpdateSettings, onUpdateSettingsOpened, installedVersion, children }: Props) {
  const { t } = useInterfaceLanguage()
  const [compact, setCompact] = useState(() => matchMedia(compactWindow).matches)
  const [pinned, setPinned] = useState(() => readWorkspacePreference("jard.sidebar") !== "collapsed")
  const [overlay, setOverlay] = useState(false)
  const expanded = compact ? overlay : pinned
  const [showSessions, setShowSessions] = useState(true)
  const [searchOpen, setSearchOpen] = useState(false)
  const [pane, setPane] = useState<Pane>()
  const [meetingQuery, setMeetingQuery] = useState("")
  const [annotateQuery, setAnnotateQuery] = useState("")
  const [screenshotRequest, setScreenshotRequest] = useState<WindowNavigation>()
  const [dictationTab, setDictationTab] = useState<"history" | "settings">("history")
  const [meetingsTab, setMeetingsTab] = useState<"recordings" | "settings">("recordings")
  const [annotateTab, setAnnotateTab] = useState<"annotations" | "settings">("annotations")
  const [settingsPage, setSettingsPage] = useState("general")
  const [windowNavigation, setWindowNavigation] = useState<WindowNavigation>()
  const [dictationNavigationId, setDictationNavigationId] = useState<string>()
  const [outputRequest, setOutputRequest] = useState<string>()
  const paneMain = useRef<HTMLElement>(null)
  const settingsScope = useRef<HTMLDivElement>(null)
  const focusPaneTitle = useCallback(() => {
    paneMain.current?.querySelector<HTMLHeadingElement>(".workspace-pane-header h1")?.focus({ preventScroll: true })
  }, [])
  const [selectionError, setSelectionError] = useState("")
  const [actionNotice, setActionNotice] = useState("")
  const [annotationPending, setAnnotationPending] = useState(false)
  const [deleting, setDeleting] = useState<SessionSummary | null>(null)
  const [deletePending, setDeletePending] = useState(false)
  const [deleteError, setDeleteError] = useState("")
  const list = useSessionList(expanded && showSessions, "", currentId ?? "")
  const request = useRef<AbortController | null>(null)
  const searchButton = useRef<HTMLButtonElement>(null)
  const toggleButton = useRef<HTMLButtonElement>(null)
  const overlayToggleButton = useRef<HTMLButtonElement>(null)
  const deleteButton = useRef<HTMLButtonElement>(null)
  const workspaceFrame = useRef<HTMLDivElement>(null)
  const scrollPointer = useRef<[number, number] | null>(null)
  const handledUpdateSettings = useRef<string>(undefined)
  const handledNavigation = useRef<string>(undefined)

  useEffect(() => {
    const media = matchMedia(compactWindow)
    function resize() { setCompact(media.matches); setOverlay(false) }
    media.addEventListener("change", resize)
    return () => media.removeEventListener("change", resize)
  }, [])
  useEffect(() => () => request.current?.abort(), [])
  useEffect(() => {
    if (busy) request.current?.abort()
  }, [busy])

  function toggle() {
    if (compact) { setOverlay(!overlay); return }
    setPinned(!pinned)
    writeWorkspacePreference("jard.sidebar", pinned ? "collapsed" : "expanded")
  }
  function search() {
    if (busy || deleting) return
    setOverlay(false)
    setSelectionError("")
    setSearchOpen(true)
  }
  useEffect(() => {
    function keydown(event: KeyboardEvent) {
      if (scrollKeys.has(event.key)) {
        if (workspaceFrame.current) scrollWorkspace(event, workspaceFrame.current, scrollPointer.current)
        return
      }
      if (pane || event.defaultPrevented || !(event.metaKey || event.ctrlKey) || event.altKey || event.repeat || event.isComposing) return
      if (event.key.toLowerCase() === "k" && !event.shiftKey) {
        if (busy || deleting || document.querySelector('[role="alertdialog"]')) return
        event.preventDefault()
        setOverlay(false)
        setSelectionError("")
        setSearchOpen(true)
      }
    }
    window.addEventListener("keydown", keydown)
    return () => window.removeEventListener("keydown", keydown)
  }, [busy, deleting, pane])

  const openPane = useCallback((next?: Pane) => {
    if (importing) return
    request.current?.abort()
    setSelectionError("")
    setOverlay(false)
    setOutputRequest(undefined)
    setPane(current => {
      if (next === "dictation" && current !== "dictation") setDictationTab("history")
      if (next === "meetings" && current !== "meetings") setMeetingsTab("recordings")
      if (next === "annotate" && current !== "annotate") setAnnotateTab("annotations")
      return next
    })
  }, [importing])
  function openHighlight(destination: HighlightDestination) {
    if (destination === "meetings") {
      openPane("meetings")
      return
    }
    const { page, anchor } = highlightSettings[destination]
    setSettingsPage(page)
    requestAnimationFrame(() => {
      const scope = settingsScope.current
      const row = scope?.querySelector<HTMLElement>(anchor)
      if (!scope) return
      if (!row) {
        focusPaneTitle()
        return
      }
      if (row.closest("[hidden]")) return
      const control = revealSetting(row, scope)
      if (destination === "sounds" && control.getAttribute("aria-haspopup") === "dialog") control.click()
    })
  }
  useEffect(() => {
    if (!openUpdateSettings || busy || deleting || handledUpdateSettings.current === openUpdateSettings) return
    const frame = requestAnimationFrame(() => {
      handledUpdateSettings.current = openUpdateSettings
      let opened = false
      try {
        opened = sessionStorage.getItem("jard.updateSettingsRequest") === openUpdateSettings
        sessionStorage.setItem("jard.updateSettingsRequest", openUpdateSettings)
      } catch { /* The component still handles the current request once. */ }
      if (!opened) {
        setSearchOpen(false)
        setSettingsPage("general")
        openPane("settings")
      }
      onUpdateSettingsOpened?.(openUpdateSettings)
    })
    return () => cancelAnimationFrame(frame)
  }, [openUpdateSettings, busy, deleting, openPane, onUpdateSettingsOpened])
  useEffect(() => {
    if (!native && !document.documentElement.hasAttribute("data-jaro-desktop-client")) return
    let active = true
    let receivedEvent = false
    function receive(event: WindowEventMap["native-sdk:jard-window-navigation"]) {
      receivedEvent = true
      setWindowNavigation(event.detail)
    }
    window.addEventListener("native-sdk:jard-window-navigation", receive)
    void native?.request("windowNavigation").then(snapshot => {
      if (active && !receivedEvent && snapshot?.navigation) setWindowNavigation(snapshot.navigation)
    }).catch(() => { /* Older desktop hosts have no window navigation. */ })
    return () => {
      active = false
      window.removeEventListener("native-sdk:jard-window-navigation", receive)
    }
  }, [native])
  const liveTarget = windowNavigation?.pane === "live-meeting" ? windowNavigation.session : undefined
  const callStatus = callBar?.calls.status
  const activeCall = callStatus?.active
  const staleLiveTarget = !!liveTarget && !!callStatus && (activeCall?.id !== liveTarget || !!activeCall.saving)
  const canJoinLive = !!liveTarget && !!callBar?.canView && activeCall?.id === liveTarget && !activeCall.saving
  const openLiveMeeting = useEffectEvent((session?: string) => {
    openPane()
    const call = callBar?.calls.status?.active
    if (session && session !== shownCaptureId && callBar && call?.id === session) {
      callBar.onView(call)
    } else if (shownCaptureId) {
      onShowLiveMeeting()
    }
    requestAnimationFrame(() => document.querySelector<HTMLElement>("[data-live-transcript]")?.focus({ preventScroll: true }))
  })
  useEffect(() => {
    if (!windowNavigation || importing || deleting || handledNavigation.current === windowNavigation.id) return
    const { pane: destination, session } = windowNavigation
    const availableWhileBusy = destination === "live-meeting" || destination === "vocabulary" || destination === "add-term" ||
      (destination === "meeting-library" && !session)
    if (busy && !availableWhileBusy) return
    if (liveTarget && !staleLiveTarget && shownCaptureId !== liveTarget && !canJoinLive) return
    // The native host can send navigation before the reopened WebView paints.
    const timer = window.setTimeout(() => {
      handledNavigation.current = windowNavigation.id
      if (!native) {
        void fetch(`/api/portable/workspace/window-navigation/${windowNavigation.id}`, { method: "POST" }).catch(() => {})
      }
      if (staleLiveTarget) return
      try {
        if (sessionStorage.getItem("jard.windowNavigation") === windowNavigation.id) return
        sessionStorage.setItem("jard.windowNavigation", windowNavigation.id)
      } catch { /* The current workspace still handles the request once. */ }
      setSearchOpen(false)
      const { id } = windowNavigation
      if (destination === "vocabulary" || destination === "add-term") {
        onOpenVocabulary?.(destination === "add-term")
      } else if (destination === "live-meeting") {
        // Commit the transcript tab before the next frame tries to focus it.
        flushSync(() => openLiveMeeting(session))
      } else if (destination === "home") {
        openPane()
      } else if (destination === "dictation" || destination === "history") {
        setDictationNavigationId(id)
        setDictationTab("history")
        openPane("dictation")
      } else if (destination === "output") {
        setSettingsPage("dictation")
        openPane("settings")
        setOutputRequest(id)
      } else if (destination === "annotate" && windowNavigation.screenshot && !native) {
        if (Date.now() >= (windowNavigation.expiresAt ?? 0)) return
        setAnnotateQuery("")
        setAnnotateTab("annotations")
        setScreenshotRequest(windowNavigation)
        openPane("annotate")
      } else if (destination === "meeting-library") {
        if (session && isSessionIdentifier(session)) {
          openPane()
          writeSessionRoute(session)
          window.dispatchEvent(new PopStateEvent("popstate"))
        } else {
          setMeetingsTab("recordings")
          openPane("meetings")
        }
      } else {
        setSettingsPage(destination === "settings" ? "general" : destination)
        openPane("settings")
      }
    }, 0)
    return () => window.clearTimeout(timer)
  }, [windowNavigation, busy, importing, deleting, openPane, onOpenVocabulary, native, liveTarget, staleLiveTarget, shownCaptureId, canJoinLive])
  useEffect(() => {
    if (!pane) return
    focusPaneTitle()
    window.scrollTo(0, 0)
    const close = () => { if (!importing) setPane(undefined) }
    window.addEventListener("popstate", close)
    return () => window.removeEventListener("popstate", close)
  }, [pane, importing, focusPaneTitle])

  function home() {
    if (busy) return
    request.current?.abort()
    setOverlay(false)
    setSelectionError("")
    setPane(undefined)
    onHome()
  }
  async function select(id: string) {
    if (busy) return
    request.current?.abort()
    setSelectionError("")
    const abort = new AbortController()
    request.current = abort
    try {
      const session = await readSession(id, abort.signal)
      if (abort.signal.aborted) return
      setOverlay(false)
      setPane(undefined)
      onSelect(session)
    } catch (error) {
      if (!abort.signal.aborted) setSelectionError(error instanceof Error ? error.message : "Could not open session.")
    }
  }
  function confirmTrash(row: SessionSummary, trigger: HTMLButtonElement) {
    deleteButton.current = trigger
    setDeleteError("")
    setDeleting(row)
  }
  async function annotationAction(id: string, action: "copy" | "reveal") {
    if (busy || annotationPending) return
    setAnnotationPending(true)
    setSelectionError("")
    setActionNotice("")
    try {
      if (action === "copy") {
        const { includedImage } = await copySavedAnnotation(id, native)
        setActionNotice(t(includedImage ? "Copied context and contact sheet for rich-text paste." : "Copied annotation context."))
      } else {
        await revealSavedAnnotation(id, native)
      }
    } catch (error) {
      setSelectionError(error instanceof Error ? error.message : t("Could not open the annotation."))
    } finally {
      setAnnotationPending(false)
    }
  }
  async function remove() {
    if (!deleting || deletePending || busy) return
    setDeletePending(true)
    try {
      if (deleting.annotation) {
        const saved = deleting.id !== currentId || await onSaveNotesBeforeArchive()
        if (!saved || hasSessionDrafts(deleting.id)) {
          throw new Error(t("Save the annotation’s draft notes and Overview before moving it to Trash."))
        }
        await flushWorkspaceDrafts()
      }
      const response = await fetch("/api/sessions/" + deleting.id + (deleting.annotation ? "/annotation" : ""), { method: "DELETE" })
      if (!response.ok && response.status !== 404) {
        const body = await response.json().catch(() => null)
        throw new Error(typeof body?.detail === "string" ? body.detail : t("Could not delete session."))
      }
      setSelectionError("")
      setActionNotice(response.status === 202 ? t("Meeting archived. Jaro will retry moving it to the Trash.")
        : deleting.annotation ? t("Annotation moved to Trash.") : "")
      onDelete(deleting.id)
      deleteButton.current = null
      setDeleting(null)
      if (deleting.meeting) window.dispatchEvent(new Event("jard-meeting-retention"))
      else if (deleting.annotation) window.dispatchEvent(new Event("jard-annotation-retention"))
      else list.refresh()
    } catch (error) {
      setDeleteError(error instanceof Error ? error.message : "Could not delete session.")
    } finally { setDeletePending(false) }
  }

  function tools(inOverlay = false) {
    const sidebarLabel = expanded ? "Hide sidebar" : "Show sidebar"
    return <div className="sidebar-tools">
      <Tooltip.Root>
        <Tooltip.Trigger asChild>
          <button ref={inOverlay ? overlayToggleButton : toggleButton} type="button" onClick={toggle}
            aria-expanded={expanded} aria-controls="workspace-sidebar" aria-label={sidebarLabel}>
            <PanelLeft aria-hidden="true" />
          </button>
        </Tooltip.Trigger>
        <Tooltip.Portal><Tooltip.Content side="bottom" sideOffset={6} className="sidebar-tip">
          {sidebarLabel}
        </Tooltip.Content></Tooltip.Portal>
      </Tooltip.Root>
      <Tooltip.Root>
        <Tooltip.Trigger asChild>
          <button ref={inOverlay ? undefined : searchButton} type="button" className="sidebar-search-trigger"
            aria-label={t("Search sessions")} aria-keyshortcuts="Meta+K Control+K" disabled={busy} onClick={search}>
            <Search aria-hidden="true" />
          </button>
        </Tooltip.Trigger>
        <Tooltip.Portal><Tooltip.Content side="bottom" sideOffset={6} className="sidebar-tip">
          {t("Search")} <kbd>{/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K"}</kbd>
        </Tooltip.Content></Tooltip.Portal>
      </Tooltip.Root>
    </div>
  }
  function revealSettingsPage(row: HTMLElement) {
    const page = row.closest<HTMLElement>("[data-settings-page]")?.dataset.settingsPage
    if (page) setSettingsPage(page)
  }

  const navigation = <nav id="workspace-sidebar" aria-label="Workspace" className="sidebar-navigation">
    <button className="sidebar-home" disabled={busy} onClick={home} aria-current={!pane && !currentId ? "page" : undefined}>
      <House aria-hidden="true" />{t("Home")}
    </button>
    {dictation && <button type="button" className="sidebar-home" disabled={busy}
      aria-current={pane === "dictation" ? "page" : undefined} onClick={() => {
        if (pane !== "dictation") setDictationNavigationId(undefined)
        openPane("dictation")
      }}>
      <Mic aria-hidden="true" />{t("Dictation")}
    </button>}
    {(meetingOptions || portableMeeting) && <button type="button" className="sidebar-home"
      aria-current={pane === "meetings" ? "page" : undefined} onClick={() => openPane("meetings")}>
      <UsersRound aria-hidden="true" />{t("Meetings")}
    </button>}
    {(annotateOptions || portableAnnotate || settings?.annotate) && <button type="button" className="sidebar-home"
      aria-current={pane === "annotate" ? "page" : undefined} onClick={() => openPane("annotate")}>
      <Scan aria-hidden="true" />{t("Annotate")}
    </button>}
    {pane === "settings" && expanded && !compact && !busy &&
      <SidebarSettingsSearch scope={settingsScope} onReveal={revealSettingsPage} />}
    <button className="sidebar-section" aria-expanded={showSessions} aria-controls="sidebar-sessions"
      onClick={() => setShowSessions(!showSessions)}>
      {t("Sessions")}<ChevronDown aria-hidden="true" />
    </button>
    <div className="sidebar-list" id="sidebar-sessions" hidden={!showSessions}>
      {list.error ? <button className="sidebar-retry" onClick={list.refresh}>Couldn’t load sessions. Retry</button>
        : !list.rows.length && <p>{list.loading ? t("Loading sessions…") : t("No saved sessions yet.")}</p>}
      {list.rows.map(row => <div key={row.id} className="sidebar-row" data-current={!pane && row.id === currentId}>
        <button className="library-open" disabled={busy}
          aria-current={!pane && row.id === currentId ? "page" : undefined} title={row.name + " · " + date.format(new Date(row.created))}
          onClick={() => void select(row.id)}>
          {row.meeting ? <UsersRound aria-label="Meeting" /> : <FileAudio2 aria-hidden="true" />}<span dir="auto">{row.name}</span>
          {(row.status !== "complete" || row.finalizationPending) &&
            <small>{row.finalizationPending || row.status === "processing" ? t("Processing") : t("Interrupted")}</small>}
        </button>
        {row.annotation ? <AnnotationRowActions name={row.name} native={!!native} pending={annotationPending}
          disabled={busy || row.status === "processing" || !!row.finalizationPending}
          onCopy={() => void annotationAction(row.id, "copy")} onReveal={() => void annotationAction(row.id, "reveal")}
          onTrash={trigger => confirmTrash(row, trigger)} />
          : <button className="sidebar-delete" aria-label={"Delete " + row.name} title="Delete session"
          disabled={busy || row.status === "processing" || row.finalizationPending}
          onClick={event => confirmTrash(row, event.currentTarget)}>
          <Trash2 aria-hidden="true" />
        </button>}
      </div>)}
    </div>
    {(settings || update) && <div className="sidebar-footer">
      {settings && <button type="button" className="sidebar-home sidebar-settings" disabled={busy}
        aria-current={pane === "settings" ? "page" : undefined} onClick={() => openPane("settings")}>
        <Settings aria-hidden="true" />{t("Settings")}
      </button>}
      {update}
    </div>}
  </nav>

  const visibleSettings = settingsPages.filter(({ id }) => settings?.[id])
  return <Tooltip.Provider delayDuration={150} skipDelayDuration={300}><div ref={workspaceFrame} className="workspace-frame"
    data-sidebar={expanded && !compact} onPointerMove={event => {
      if (event.pointerType !== "touch") scrollPointer.current = [event.clientX, event.clientY]
    }} onPointerLeave={() => { scrollPointer.current = null }}>
    {!compact && <aside className="desktop-sidebar" inert={!expanded} aria-hidden={!expanded}>{navigation}</aside>}
    <div className="main-navigation-tools">{tools()}</div>
    <Dialog.Root open={compact && overlay} onOpenChange={setOverlay}>
      <Dialog.Portal>
        <Dialog.Overlay className="sidebar-backdrop" />
        <Dialog.Content className="compact-sidebar" aria-describedby={undefined}
          onEscapeKeyDown={event => {
            if (!deleting) return
            event.preventDefault()
            if (!deletePending) setDeleting(null)
          }}
          onInteractOutside={event => { if (deleting) event.preventDefault() }}
          onCloseAutoFocus={event => { event.preventDefault(); if (pane && !searchOpen) focusPaneTitle(); else if (!searchOpen) toggleButton.current?.focus() }}>
          <Dialog.Title className="sr-only">Workspace sidebar</Dialog.Title>
          {tools(true)}{navigation}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
    <div className="workspace-content" hidden={!!pane}>{children}</div>
    {callBar && <PortableCallBar {...callBar} onView={call => {
      if (importing) return
      openPane(undefined)
      callBar.onView(call)
    }} />}
    {pane && <main ref={paneMain} className="workspace-settings" data-pane={pane}>
      {pane === "dictation" && dictation?.({
        settingsContent: settings?.dictation ? visible => settings.dictation!(visible, outputRequest) : undefined,
        tab: dictationTab,
        onTabChange: setDictationTab,
        navigationId: dictationNavigationId,
      })}
      {pane === "meetings" && (meetingOptions || portableMeeting) &&
        <MeetingsWorkspace native={native} options={meetingOptions} portable={portableMeeting} calls={callBar?.calls}
          onShowLive={() => { portableMeeting?.showLive(); openPane(undefined) }}
          onImport={onImportMeeting && (async file => {
            if (await onImportMeeting(file)) setPane(current => current === "meetings" ? undefined : current)
          })}
          busy={busy} currentId={currentId} query={meetingQuery} onQuery={setMeetingQuery} onOpen={id => void select(id)}
          onTrash={confirmTrash} settingsContent={settings?.meetings}
          tab={meetingsTab} onTabChange={setMeetingsTab} />}
      {pane === "annotate" && (annotateOptions || portableAnnotate || settings?.annotate) &&
        <AnnotateWorkspace native={native} options={annotateOptions} portable={portableAnnotate} busy={busy} currentId={currentId}
          screenshotRequest={screenshotRequest} onScreenshotHandled={() => setScreenshotRequest(undefined)}
          query={annotateQuery} onQuery={setAnnotateQuery} onOpen={id => void select(id)} onTrash={confirmTrash}
          settingsContent={settings?.annotate} tab={annotateTab} onTabChange={setAnnotateTab} />}
      {pane === "settings" && settings && <Tabs value={settingsPage} onValueChange={setSettingsPage} className="workspace-pane-shell workspace-settings-tabs">
        <header className="workspace-pane-header">
          <div className="workspace-pane-header-start">
            <h1 tabIndex={-1}>{t("Settings")}</h1>
            <TabsList className="workspace-pane-tabs" aria-label={t("Settings")}>
              {visibleSettings.map(({ id, label }) => <TabsTrigger key={id} value={id}>{t(label)}</TabsTrigger>)}
              {native && <TabsTrigger value="whats-new">{t("What's new")}</TabsTrigger>}
            </TabsList>
          </div>
          <div className="workspace-pane-header-end">
            <SettingsSearch scope={settingsScope} onReveal={revealSettingsPage} />
          </div>
        </header>
        <div className="workspace-pane-body" ref={settingsScope}>
          {visibleSettings.map(({ id, label }) => <TabsContent key={id} value={id} forceMount hidden={settingsPage !== id}
            data-settings-page={id} data-setting-group={id === "general" ? t(label) : undefined}>
            {id === "dictation" ? settings.dictation?.(settingsPage === id, outputRequest) : settings[id]}
          </TabsContent>)}
          <TabsContent value="whats-new">
            <WhatsNewSettings version={installedVersion} onOpen={openHighlight} />
          </TabsContent>
        </div>
      </Tabs>}
    </main>}
    {selectionError && <div className="navigation-error" role="alert">{selectionError}
      <button onClick={() => setSelectionError("")}>Dismiss</button></div>}
    {!selectionError && actionNotice && <div className="navigation-error" role="status">{actionNotice}
      <button onClick={() => setActionNotice("")}>{t("Dismiss")}</button></div>}
    <SessionSearch open={searchOpen && !busy} onOpenChange={open => {
      setSearchOpen(open)
      if (!open) requestAnimationFrame(() => searchButton.current?.focus())
    }} onSelect={id => void select(id)} onNew={home} />
    <AlertDialog.Root open={!!deleting} onOpenChange={open => { if (!open && !deletePending) setDeleting(null) }}>
      <AlertDialog.Portal>
        <AlertDialog.Overlay className="note-language-scrim" />
        <AlertDialog.Content className="note-language-confirm" onEscapeKeyDown={event => { if (deletePending) event.preventDefault() }}
          onCloseAutoFocus={event => {
            event.preventDefault()
            const trigger = deleteButton.current
            const next = trigger?.isConnected ? trigger : overlayToggleButton.current ?? toggleButton.current
            next?.focus()
          }}>
          <AlertDialog.Title>{deleting?.meeting || deleting?.annotation
            ? t("Move “{name}” to Trash?", { name: deleting.name }) : `Delete “${deleting?.name}”?`}</AlertDialog.Title>
          <AlertDialog.Description>{deleting?.annotation
            ? t("Jaro moves the recording, narration, images, and notes to Trash as an annotation archive.")
            : deleting?.meeting
            ? t("Jaro moves the meeting and any unchanged automatic Markdown exports to the Trash. Edited exports and manually saved copies stay where they are.")
            : "This permanently removes the recording, transcript, overviews, speaker data, and chat."}</AlertDialog.Description>
          {deleteError && <p role="alert">{deleteError}</p>}
          <div className="note-language-actions">
            <AlertDialog.Cancel asChild><Button variant="ghost" size="sm" disabled={deletePending}>{t("Cancel")}</Button></AlertDialog.Cancel>
            <Button variant="destructive" size="sm" disabled={busy || deletePending} onClick={() => void remove()}>
              {deleting?.meeting || deleting?.annotation ? t("Move to Trash") : "Delete permanently"}
            </Button>
          </div>
        </AlertDialog.Content>
      </AlertDialog.Portal>
    </AlertDialog.Root>
  </div></Tooltip.Provider>
}

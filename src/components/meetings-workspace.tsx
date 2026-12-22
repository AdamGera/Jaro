import { useRef, useState, type ReactNode } from "react"
import { AudioLines, Check, Copy, FolderOpen, Search, Square, Trash2 } from "lucide-react"
import { isSettledMeeting } from "@/audio"
import type { DesktopBridge } from "@/desktop"
import { copySavedMeetingTranscript, meetingAudioWarning, meetingTimeFormat, useDesktopMeeting } from "@/desktop-meeting"
import { useInterfaceLanguage } from "@/interface-language"
import type { PortableCallControls } from "@/portable-calls"
import { useSessionList, type SessionSummary } from "@/session-list"
import { clock } from "@/speaker-activity"
import { MeetingCalendarAccess, MeetingCalendarReminders, MeetingPermissionActions, MeetingRetentionNotice } from "./desktop-meetings"
import { MeetingAudioAccess } from "./meeting-audio-access"
import { MeetingCallStart } from "./meeting-calls"
import { SettingGroup } from "./settings-rows"
import { Button } from "./ui/button"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "./ui/tabs"

export type MeetingWorkspaceOptions = { languages: string[]; elapsed: number; busy: boolean }

export type PortableMeetingControls = {
  phase: "idle" | "starting" | "recording" | "transcribing"
  elapsed: number
  canStart: boolean
  feedback: string
  audioWarning: string
  start: () => void
  stop: () => void
  showLive: () => void
}

function midnight(date: Date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
}

function meetingStart(row: SessionSummary) {
  return row.meetingStartedAt ?? row.created
}

export function MeetingsWorkspace({
  native,
  options,
  portable,
  calls,
  busy,
  currentId,
  query,
  onQuery,
  onOpen,
  onTrash,
  onShowLive,
  onImport,
  settingsContent,
  tab: controlledTab,
  onTabChange,
}: {
  native?: DesktopBridge
  options?: MeetingWorkspaceOptions
  portable?: PortableMeetingControls
  calls?: PortableCallControls
  busy: boolean
  currentId?: string
  query: string
  onQuery: (query: string) => void
  onOpen: (id: string) => void
  onTrash: (row: SessionSummary, trigger: HTMLButtonElement) => void
  onShowLive: () => void
  onImport?: (file?: File) => Promise<void>
  settingsContent?: ReactNode
  tab?: "recordings" | "settings"
  onTabChange?: (tab: "recordings" | "settings") => void
}) {
  const { t, locale, language } = useInterfaceLanguage()
  const [internalTab, setInternalTab] = useState<"recordings" | "settings">("recordings")
  const activeTab = settingsContent ? (controlledTab ?? internalTab) : "recordings"
  const setTab = (next: string) => {
    const value = next === "settings" ? "settings" : "recordings"
    setInternalTab(value)
    onTabChange?.(value)
  }

  const { meeting, act, pending, feedback } = useDesktopMeeting(native)
  const recording = portable ? portable.phase === "recording" : meeting?.phase === "recording" || meeting?.phase === "callEnded"
  const audioWarning = portable ? portable.audioWarning : meetingAudioWarning(meeting)
  const phase = portable ? (portable.phase === "transcribing" ? "saving" : portable.phase) : meeting?.phase
  const saving = phase === "starting" || phase === "stopping" || phase === "saving"
  const disabled = portable ? saving || (!recording && !portable.canStart)
    : !meeting || pending || saving || (!recording && (busy || options?.busy || meeting.busy || !!meeting.permission || !!meeting.recoveryAvailable))
  const list = useSessionList(activeTab === "recordings", query, [currentId, meeting?.session, phase].join(":"), true)
  const showSetup = !list.loading && !list.error && !list.rows.length && !query.trim() && !recording && !saving &&
    (native ? !!meeting && !meeting.managed && !meeting.busy && !meeting.recoveryAvailable : !!calls?.status)
  const [copying, setCopying] = useState("")
  const [copied, setCopied] = useState("")
  const [copyError, setCopyError] = useState("")
  const [importing, setImporting] = useState(false)
  const [importError, setImportError] = useState("")
  const importInput = useRef<HTMLInputElement>(null)
  const importDisabled = busy || importing || saving || pending ||
    (native ? !meeting || meeting.busy || !!options?.busy : !portable?.canStart)
  const dateFormat = new Intl.DateTimeFormat(locale, { dateStyle: "medium" })
  const timeFormat = meetingTimeFormat(locale, language?.clock)
  const now = new Date()
  const today = midnight(now)
  const yesterday = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime()
  const groups = new Map<number, SessionSummary[]>()
  const byStart = [...list.rows].sort((left, right) => Date.parse(meetingStart(right)) - Date.parse(meetingStart(left)))
  for (const row of byStart) {
    const day = midnight(new Date(meetingStart(row)))
    const group = groups.get(day)
    if (group) group.push(row)
    else groups.set(day, [row])
  }

  async function copyTranscript(row: SessionSummary) {
    setCopying(row.id)
    setCopied("")
    setCopyError("")
    try {
      await copySavedMeetingTranscript(row.id, native)
      setCopied(row.id)
    } catch (error) {
      setCopyError(error instanceof Error ? error.message : t("Could not copy the transcript."))
    } finally { setCopying("") }
  }

  async function importAudio(file?: File) {
    if (!onImport) return
    setImportError("")
    setImporting(true)
    try {
      await onImport(file)
    } catch (error) {
      setImportError(error instanceof Error ? t(error.message) : t("Could not import the meeting audio."))
    } finally {
      setImporting(false)
    }
  }

  return <Tabs value={activeTab} onValueChange={setTab} className="workspace-pane-shell">
    <header className="workspace-pane-header">
      <div className="workspace-pane-header-start">
        <h1 tabIndex={-1}>{t("Meetings")}</h1>
        {settingsContent && <TabsList className="workspace-pane-tabs" aria-label={t("Meetings")}>
          <TabsTrigger value="recordings">{t("Recordings")}</TabsTrigger>
          <TabsTrigger value="settings">{t("Settings")}</TabsTrigger>
        </TabsList>}
      </div>
      <div className="workspace-pane-header-end">
        {meeting?.managed ? <p className="workspace-pane-header-note" role="status">{t("Meetings are managed by your organization.")}</p> : <>
          {recording && <span className="meeting-live-time" aria-label={t("Meeting recording time")}>
            <span aria-hidden="true" /><bdi>{clock(portable?.elapsed ?? options?.elapsed ?? 0)}</bdi>
          </span>}
          {recording && <Button variant="outline" size="sm" disabled={pending}
            onClick={() => portable ? onShowLive() : void act({ action: "showLiveTranscript" })}>{t("View live transcript")}</Button>}
          {onImport && !recording && <Button size="sm" variant="outline" disabled={importDisabled}
            onClick={() => native ? void importAudio() : importInput.current?.click()}>
            <FolderOpen aria-hidden="true" />
            {t(importing ? "Importing audio…" : "Import audio…")}
          </Button>}
          {onImport && !native && <input ref={importInput} type="file" accept="audio/*,.wav,.m4a,.mp3,.aif,.aiff,.caf" hidden
            onChange={event => {
              const file = event.currentTarget.files?.[0]
              event.currentTarget.value = ""
              if (file && !recording && !importDisabled) void importAudio(file)
            }} />}
          <Button size="sm" variant={recording ? "outline" : "default"}
            disabled={disabled || importing}
            onClick={() => portable ? (recording ? portable.stop() : portable.start())
              : void act(recording ? { action: "stop" } : { action: "start", languages: options?.languages ?? [] })}>
            {recording ? <Square aria-hidden="true" /> : <AudioLines aria-hidden="true" />}
            {phase === "stopping" ? t("Stopping…") : phase === "saving" ? t("Saving…") : phase === "starting" ? t("Starting…") :
              recording ? t("Stop & Save") : t("Record Meeting")}
          </Button>
        </>}
      </div>
    </header>

    <div className="workspace-pane-body">
      <TabsContent value="recordings">
        <div className="meetings-workspace">
          {importError && <p className="meeting-workspace-error" role="alert">{importError}</p>}
          {(portable?.feedback || feedback || meeting?.message) && <p className="meeting-status" role="status">
            {portable?.feedback || feedback || meeting?.message}</p>}
          {audioWarning && <p className="meeting-status" role="alert">{t(audioWarning)}</p>}
          {meeting?.permission && !meeting.managed && !meeting.busy ?
            <MeetingPermissionActions permission={meeting.permission} act={act} pending={pending} busy={busy || !!options?.busy} /> : null}
          {showSetup ? <div className="meeting-workspace-setup dictation-preferences">
            <SettingGroup id="meeting-first-run" title={t("Before your first meeting")}>
              {native ? <MeetingAudioAccess native={native} busy={pending || busy} /> : null}
              {native && meeting ? <MeetingCallStart detection={meeting.detection} policy={meeting.defaultPolicy} pending={pending}
                onChange={request => void act(request)} /> :
                calls?.status ? <MeetingCallStart detection={calls.status.enabled} policy={calls.status.defaultPolicy} pending={calls.pending}
                  onChange={request => void calls.update(request)} /> : null}
              {meeting?.calendar ? <>
                <MeetingCalendarAccess calendar={meeting.calendar} act={act} pending={pending} />
                <MeetingCalendarReminders calendar={meeting.calendar} act={act} pending={pending} />
              </> : null}
            </SettingGroup>
            <MeetingRetentionNotice />
          </div> : null}
          <label className="meeting-workspace-search">
            <Search aria-hidden="true" />
            <input type="search" aria-label={t("Search meetings")} placeholder={t("Search meetings…")} value={query}
              onChange={event => onQuery(event.target.value)} />
          </label>
          {copyError && <p className="meeting-workspace-error" role="alert">{copyError}</p>}
          {copied && <span role="status" className="sr-only">{t("Copied meeting transcript.")}</span>}
          <div className="meeting-workspace-list" aria-busy={list.loading}>
            {list.error ? <p role="alert">{t(list.error)}{" "}
              <Button size="sm" variant="ghost" onClick={list.refresh}>{t("Retry")}</Button></p> :
              list.loading ? <p role="status">{t("Loading meetings…")}</p> :
              !list.rows.length && !showSetup ? <p role="status">{query.trim() ? t("No meetings match.") : t("No meetings yet.")}</p> : null}
            {Array.from(groups, ([day, rows]) => <section key={day}>
              <h2>{day === today ? t("Today") : day === yesterday ? t("Yesterday") : dateFormat.format(day)}</h2>
              <ul>{rows.map(row => {
                const settled = isSettledMeeting(row)
                const status = row.finalizationPending ? "processing" : row.status
                return <li key={row.id} className="meeting-workspace-row" data-current={currentId === row.id}>
                  <button className="meeting-workspace-open" type="button" disabled={busy || importing}
                    onClick={() => onOpen(row.id)}>
                    <strong dir="auto">{row.name}</strong>
                    <small>
                      {status !== "complete" && <span className="session-status-pill" data-status={status}>
                        {t(status === "processing" ? "Processing" : "Interrupted")}
                      </span>}
                      {[row.meetingProvider && t(row.meetingProvider), row.duration == null ? "" : clock(row.duration)].filter(Boolean).join(" · ")}
                    </small>
                    {status === "interrupted" && row.interruption &&
                      <span className="meeting-workspace-interruption" dir="auto">{t(row.interruption)}</span>}
                  </button>
                  <time dateTime={meetingStart(row)}>{timeFormat.format(new Date(meetingStart(row)))}</time>
                  <Button size="icon-sm" variant="ghost" disabled={!settled || busy || importing || !!copying} onClick={() => void copyTranscript(row)}
                    aria-label={copied === row.id ? t("Copied") : t("Copy transcript")} title={t("Copy transcript")}>
                    {copied === row.id ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
                  </Button>
                  <Button size="icon-sm" variant="ghost" disabled={!settled || busy || importing} onClick={event => onTrash(row, event.currentTarget)}
                    aria-label={t("Move meeting to Trash")} title={t("Move to Trash")}><Trash2 aria-hidden="true" /></Button>
                </li>
              })}</ul>
            </section>)}
          </div>
        </div>
      </TabsContent>
      {settingsContent && <TabsContent value="settings" data-settings-page="meetings">
        {settingsContent}
      </TabsContent>}
    </div>
  </Tabs>
}

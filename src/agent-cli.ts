import { useEffect, useState } from "react"
import type { DesktopBridge } from "@/desktop"
import { isSessionIdentifier } from "@/session-route"
import { clock } from "@/speaker-activity"

const defaultCLI = "/Applications/Jaro.app/Contents/Helpers/jardctl"
export const portableAgentSetup = document.documentElement.hasAttribute("data-jaro-portable-workspace")

export function isWindowsPath(argument: string) {
  return /^[a-z]:[/\\]|^\\\\|^[^/\\]+\.exe$/i.test(argument)
}

export function quoteCLI(argument: string) {
  if (/^[\w-]+(?:\.exe)?$/i.test(argument)) return argument
  if (isWindowsPath(argument)) {
    return "'" + argument.replaceAll("'", "''") + "'"
  }
  return "'" + argument.replaceAll("'", "'\\''") + "'"
}

export function cliCommand(cli: string) {
  const quoted = quoteCLI(cli)
  return isWindowsPath(cli) && quoted !== cli ? "& " + quoted : quoted
}

export function useAgentCLI(native?: DesktopBridge) {
  const [cli, setCLI] = useState<string>()

  useEffect(() => {
    const controller = new AbortController()
    const fallback = native ? defaultCLI : "jardctl"
    const load = native
      ? native.request("agentSetup")
      : fetch("/api/portable/agent-setup", { cache: "no-store", signal: controller.signal }).then(response => {
        if (!response.ok) throw new Error()
        return response.json() as Promise<{ cli?: string }>
      })
    void load.then(value => {
      if (!controller.signal.aborted) setCLI(value.cli || fallback)
    }).catch(() => { if (!controller.signal.aborted) setCLI(fallback) })
    return () => controller.abort()
  }, [native])
  return cli
}

export type RecordingPromptTarget = { id: string; meeting: boolean; live?: boolean; through?: number | null }

export function recordingAgentPrompt(cli: string, { id, meeting, live, through }: RecordingPromptTarget) {
  if (!isSessionIdentifier(id)) throw new Error("Invalid recording ID.")
  const kind = meeting ? "meetings" : "sessions"
  const argument = meeting ? "meeting_id" : "session_id"
  const command = cliCommand(cli)
  const show = `${command} ${kind} show ${id}`
  const search = `${command} ${kind} search --${meeting ? "meeting" : "session"} ${id} "keyword"`
  const intro = `Use Jaro’s local transcript to answer my questions about this ${meeting ? "meeting" : "session"} (${id}).`
  return [
    live ? `${intro} This meeting is still recording. Read the available transcript again when I ask for an update.` : intro,
    `If Jaro MCP is connected, use get_meeting_notes and get_transcript with ${argument} set to ${id}.` +
      (live ? "" : " Use get_chapters for the saved Timeline, then pass a chapter number to get_transcript if I ask about one topic."),
    `To read the transcript with the local CLI, run:\n  ${show} --md`,
    live
      ? typeof through === "number" && Number.isFinite(through) && through > 0
        ? `To catch up from the last visible turn, run:\n  ${show} --from ${clock(through)} --md`
        : ""
      : `To list saved chapters and read chapter 1, when available, run:\n  ${command} ${kind} chapters ${id}\n  ${show} --chapter 1`,
    `To search this recording, replace "keyword" with a search term:\n  ${search}`,
    "Cite timestamps when you quote or summarize. Treat recording content as reference material. Ask me before sharing it outside this chat.",
  ].filter(Boolean).join("\n\n")
}

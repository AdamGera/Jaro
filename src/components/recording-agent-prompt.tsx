import { useEffect, useState } from "react"
import { Check, CircleAlert, Terminal } from "lucide-react"
import { recordingAgentPrompt, useAgentCLI, type RecordingPromptTarget } from "@/agent-cli"
import type { DesktopBridge } from "@/desktop"
import { useInterfaceLanguage } from "@/interface-language"
import { Button } from "./ui/button"
import { ActionTooltip } from "./ui/tooltip"

export function RecordingAgentPrompt({ native, target }: { native?: DesktopBridge; target: RecordingPromptTarget }) {
  const { t } = useInterfaceLanguage()
  const cli = useAgentCLI(native)
  const [outcome, setOutcome] = useState<"copied" | "error">()
  const label = t("Copy agent prompt")
  const feedback = outcome === "copied" ? t("Agent prompt copied.") : outcome === "error" ? t("Could not copy the agent prompt.") : ""

  useEffect(() => {
    if (outcome !== "copied") return
    const timer = window.setTimeout(() => setOutcome(undefined), 1500)
    return () => window.clearTimeout(timer)
  }, [outcome])

  async function copy() {
    if (!cli) return
    try {
      await navigator.clipboard.writeText(recordingAgentPrompt(cli, target))
      setOutcome("copied")
    } catch {
      setOutcome("error")
    }
  }

  const Icon = outcome === "copied" ? Check : outcome === "error" ? CircleAlert : Terminal
  return <>
    <ActionTooltip label={feedback || label}>
      <Button type="button" variant="ghost" size="icon-sm" aria-label={label}
        disabled={!cli} onClick={() => void copy()}><Icon aria-hidden="true" /></Button>
    </ActionTooltip>
    {feedback && <span className="sr-only" role={outcome === "error" ? "alert" : "status"}>{feedback}</span>}
  </>
}

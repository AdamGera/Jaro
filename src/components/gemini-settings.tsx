import { useEffect, useRef, useState } from "react"
import { KeyRound, Mic, Users } from "lucide-react"
import { useInterfaceLanguage } from "@/interface-language"
import { SettingGroup, SettingRow } from "./settings-rows"
import { Button } from "./ui/button"

const endpoint = "/api/settings/gemini"
type Settings = {
  meetings: boolean
  dictation: boolean
  source: "environment" | "system" | "unavailable" | null
  warning: string | null
}

export function GeminiSettings() {
  const { t } = useInterfaceLanguage()
  const input = useRef<HTMLInputElement>(null)
  const [settings, setSettings] = useState<Settings>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [editing, setEditing] = useState(false)
  const [removing, setRemoving] = useState(false)
  const source = settings?.source
  const configured = source === "environment" || source === "system"

  useEffect(() => {
    const controller = new AbortController()
    fetch(endpoint, { signal: controller.signal, cache: "no-store" }).then(response => {
      if (!response.ok) throw new Error()
      return response.json()
    }).then(value => {
      if (!controller.signal.aborted) setSettings(value)
    }).catch(() => {
      if (!controller.signal.aborted) setError("Couldn’t read Gemini settings. Reopen Settings to try again.")
    })
    return () => controller.abort()
  }, [])

  async function update(change: Partial<Pick<Settings, "meetings" | "dictation">> | { key: string | null }) {
    setBusy(true)
    setError("")
    try {
      const response = await fetch(endpoint, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(change),
      })
      if (response.status === 400) {
        setError((await response.json()).detail)
        return
      }
      if (!response.ok) throw new Error()
      setSettings(await response.json())
      setEditing(false)
      setRemoving(false)
    } catch {
      setError("Couldn’t change Gemini settings. Try again.")
    } finally {
      setBusy(false)
    }
  }

  const detail = source === "environment" ? "Using GEMINI_API_KEY from the engine environment."
    : source === "system" ? "Saved in your system credential store."
    : source === "unavailable" ? "Unlock your system credential store or set GEMINI_API_KEY and restart Jaro."
    : "Save a key in your system credential store or set GEMINI_API_KEY before starting Jaro."

  return <SettingGroup id="gemini-transcription-title" title={t("Gemini Transcribe 1")}>
    <SettingRow icon={KeyRound} title={t("Gemini API key")} anchor="gemini-api-key" label={false}
      detail={t(removing ? "Removing this key turns off both Gemini options." : detail)}>
      {source === "system" && !editing && <div className="flex shrink-0 gap-1">
        {removing ? <>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => setRemoving(false)}>{t("Cancel")}</Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => void update({ key: null })}>{t("Remove key")}</Button>
        </> : <>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => setEditing(true)}>{t("Replace")}</Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => setRemoving(true)}>{t("Remove")}</Button>
        </>}
      </div>}
      {settings && (source === null || editing) && <form className="gemini-key" autoComplete="off" onSubmit={event => {
        event.preventDefault()
        if (!input.current) return
        void update({ key: input.current.value })
        input.current.value = ""
      }}>
        <input ref={input} required type="password" autoComplete="off" spellCheck={false} maxLength={512}
          aria-label={t("Gemini API key")} placeholder={t("Paste API key")} disabled={busy} />
        <Button size="sm" variant="outline" type="submit" disabled={busy}>{t(busy ? "Checking…" : "Verify and save")}</Button>
        {editing && <Button size="sm" variant="ghost" type="button" disabled={busy}
          onClick={() => { setEditing(false); setError("") }}>{t("Cancel")}</Button>}
      </form>}
    </SettingRow>
    {(["meetings", "dictation"] as const).map(scope => <SettingRow key={scope}
      icon={scope === "meetings" ? Users : Mic} title={t(scope === "meetings" ? "Meetings" : "Dictation")}
      detail={t(scope === "meetings"
        ? "Send recorded and imported meetings to Google for the final transcript. Speaker labels stay local."
        : "Send finished system and note dictations to Google. Live previews stay local.")}>
      {labels => <input {...labels} type="checkbox" role="switch" checked={settings?.[scope] ?? false}
        disabled={busy || removing || (!configured && !settings?.[scope])}
        onChange={event => void update({ [scope]: event.currentTarget.checked })} />}
    </SettingRow>)}
    <p className="update-settings-feedback">{t("Google API charges may apply. If Gemini is unavailable, Jaro transcribes locally.")}</p>
    {settings?.warning && <p className="update-settings-feedback" role="status">{t(settings.warning)}</p>}
    {error && <p className="update-settings-feedback" role="alert">{t(error)}</p>}
  </SettingGroup>
}

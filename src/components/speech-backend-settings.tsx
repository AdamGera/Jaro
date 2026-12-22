import { useEffect, useId, useState } from "react"
import { AudioLines, Languages } from "lucide-react"
import { Popover } from "radix-ui"
import { useInterfaceLanguage } from "@/interface-language"
import { SettingGroup, SettingRow } from "./settings-rows"
import { GeminiSettings } from "./gemini-settings"
import { Button } from "./ui/button"

const endpoint = "/api/settings/speech-model"
const models = {
  rumble: "Rumble2 Flash",
  "cohere-nano": "Cohere Transcribe 2 Nano",
  cohere: "Cohere Transcribe 2",
} as const
type Model = keyof typeof models
type Cohere = Exclude<Model, "rumble">
type SpeechSettings = {
  model: Model
  cohereAvailable: boolean
  installed: Cohere[]
  pending: Cohere | null
  progress: number
  error: Cohere | null
  supportedLanguages?: Partial<Record<Model, string[]>>
}

function ModelLanguageMenu({ model, codes }: { model: Model; codes: string[] }) {
  const { locale, t } = useInterfaceLanguage()
  const label = t("Supported languages for {model}", { model: models[model] })
  const names = new Intl.DisplayNames(locale, { type: "language" })
  const languages = codes.map(code => ({
    code,
    name: code === "zh" && model !== "rumble" ? t("Mandarin Chinese") : names.of(code) ?? code,
  })).sort((first, second) => first.name.localeCompare(second.name, locale))

  return <Popover.Root>
    <Popover.Trigger asChild>
      <Button type="button" variant="ghost" size="icon-sm" aria-label={label} title={label}>
        <Languages aria-hidden="true" />
      </Button>
    </Popover.Trigger>
    <Popover.Portal>
      <Popover.Content align="end" sideOffset={6} collisionPadding={12} aria-label={label}
        className="z-[52] max-h-[min(22rem,var(--radix-popover-content-available-height))] max-w-[calc(100vw-1.5rem)] overflow-y-auto rounded-xl border border-[var(--line)] bg-[var(--surface)] p-3 shadow-[var(--surface-shadow)]">
        <h4 className="mb-2 text-sm font-semibold">{t("Supported languages")}</h4>
        <ul role="list" className="grid grid-cols-2 gap-x-5 gap-y-1 text-sm">
          {languages.map(({ code, name }) => <li key={code}>{name}</li>)}
        </ul>
      </Popover.Content>
    </Popover.Portal>
  </Popover.Root>
}

export function SpeechBackendSettings() {
  return <><LocalSpeechSettings /><GeminiSettings /></>
}

function LocalSpeechSettings() {
  const { t } = useInterfaceLanguage()
  const descriptionId = useId()
  const [settings, setSettings] = useState<SpeechSettings>()
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState("")
  const pending = settings?.pending
  const [menuRevision, setMenuRevision] = useState(0)
  useEffect(() => {
    const changed = () => setMenuRevision(value => value + 1)
    window.addEventListener("native-sdk:jard-speech-model", changed)
    window.addEventListener("focus", changed)
    return () => {
      window.removeEventListener("focus", changed)
      window.removeEventListener("native-sdk:jard-speech-model", changed)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh() {
      let again = !!pending
      try {
        const response = await fetch(endpoint, { signal: controller.signal, cache: "no-store" })
        if (!response.ok) throw new Error()
        const value: SpeechSettings = await response.json()
        if (controller.signal.aborted) return
        again = !!value.pending
        setSettings(value)
        setError("")
      } catch {
        if (!controller.signal.aborted) setError("Couldn’t read the transcription model setting.")
      }
      if (again && !controller.signal.aborted) timer = setTimeout(() => void refresh(), 1500)
    }
    if (pending) timer = setTimeout(() => void refresh(), 1500)
    else void refresh()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [pending, menuRevision])

  async function select(model: Model) {
    setSaving(true)
    setError("")
    try {
      const response = await fetch(endpoint, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model }),
      })
      if (!response.ok) throw new Error()
      setSettings(await response.json())
    } catch {
      setError("Couldn’t change the transcription model. Try again.")
    } finally {
      setSaving(false)
    }
  }

  const feedback = pending ? t(settings.installed.includes(pending)
    ? "Starting {model}…" : "Downloading {model}… {percent}%", {
      model: models[pending], percent: String(settings.progress),
    }) : undefined
  const title = t("Transcription model")
  const selected = pending ?? settings?.model ?? "rumble"
  const languages = settings?.supportedLanguages?.[selected]
  const description = settings?.cohereAvailable === false
    ? t("Cohere models require the Jaro speech runtime.")
    : t("Used for live previews and local transcription.")
  return <SettingGroup id="transcription-backend-title" title={t("Transcription backend")}>
    <SettingRow icon={AudioLines} title={title} anchor="transcription-model" label={false}
      detail={<span id={descriptionId}>{description}</span>}>
      <div className="speech-model-controls flex min-w-0 items-center gap-1">
        <select aria-label={title} aria-describedby={descriptionId} value={selected}
          disabled={saving || !!pending || !settings} onChange={event => void select(event.currentTarget.value as Model)}>
          <option value="rumble">{models.rumble}</option>
          <option value="cohere-nano" disabled={!settings?.cohereAvailable}>{models["cohere-nano"]}</option>
          <option value="cohere" disabled={!settings?.cohereAvailable}>{models.cohere}</option>
        </select>
        {languages?.length ? <ModelLanguageMenu model={selected} codes={languages} /> : null}
      </div>
    </SettingRow>
    {feedback && <p className="update-settings-feedback" role="status">{feedback}</p>}
    {error && <p className="update-settings-feedback" role="alert">{t(error)}</p>}
    {settings?.error && <p className="update-settings-feedback" role="alert">
      {t("Couldn’t start {model}.", { model: models[settings.error] })}{" "}
      <Button variant="outline" size="sm" disabled={saving || !!pending}
        onClick={() => { if (settings.error) void select(settings.error) }}>{t("Retry")}</Button>
    </p>}
  </SettingGroup>
}

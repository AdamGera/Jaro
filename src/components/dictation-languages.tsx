import { Languages } from "lucide-react"
import { useInterfaceLanguage } from "@/interface-language"
import { type Language, LanguagePicker } from "./language-picker"
import { SettingDisclosure, SettingRow } from "./settings-rows"

export function DictationLanguages({ languages, selected, disabled, onlyMyLanguages, onLimit, onChange }: {
  languages: Language[]
  selected: string[]
  disabled: boolean
  onlyMyLanguages?: boolean
  onLimit: (enabled: boolean) => void
  onChange: (codes: string[]) => void
}) {
  const { t } = useInterfaceLanguage()
  const multiple = selected.length > 1
  const options = selected.map(code => languages.find(option => option.code === code) ?? { code, name: code })
  return <>
    <SettingRow icon={Languages} title={t("Language")} detail={multiple ? options.map(item => item.name).join(", ") : undefined}>
      {labels => <select {...labels} value={multiple ? "multiple" : selected[0] ?? ""} disabled={disabled || !languages.length}
        onChange={event => onChange(event.target.value ? [event.target.value] : [])}>
        <option value="">{t("Detect automatically")}</option>
        {multiple && <option value="multiple" disabled>{t("My languages")}</option>}
        {languages.map(({ code, name }) => <option key={code} value={code}>{name}</option>)}
      </select>}
    </SettingRow>
    <SettingDisclosure icon={Languages} title={t("My languages")}>
      <p className="dictation-setting-detail">{t("Add the languages you speak to guide automatic detection. Clear the list to detect without hints.")}</p>
      <LanguagePicker languages={languages} selected={options} disabled={disabled}
        onChange={items => onChange([...new Set(items.map(item => item.code))].slice(0, 25))} />
    </SettingDisclosure>
    {multiple && <SettingRow icon={Languages} title={t("Only my languages")}
      detail={t("Limit automatic language detection to the chosen languages on supported local models. Live previews may differ.")}>
      {labels => <input {...labels} type="checkbox" role="switch" checked={onlyMyLanguages ?? false}
        disabled={disabled} onChange={event => onLimit(event.target.checked)} />}
    </SettingRow>}
  </>
}

import { createContext, useContext, useEffect, useRef, useState } from "react"
import type { DesktopBridge, DesktopInterfaceLanguage } from "@/desktop"

import { readWorkspacePreference, writeWorkspacePreference } from "./workspace-drafts"

type Catalog = { choices: Record<string, string>; messages: Record<string, Record<string, string>> }
const portable = document.documentElement.hasAttribute("data-jaro-desktop-client")
const languageKey = "jard.interfaceLanguage"

function portableLanguage(catalog: Catalog, choice: string | null): DesktopInterfaceLanguage {
  const selected = choice && Object.hasOwn(catalog.choices, choice) ? choice : "system"
  const [code, ...parts] = navigator.language.toLowerCase().replaceAll("_", "-").split("-")
  const traditional = code === "zh" && !parts.includes("hans")
    && parts.some(part => ["hant", "tw", "hk", "mo"].includes(part))
  const system = traditional ? "zh-Hant" : Object.hasOwn(catalog.choices, code) ? code : "en"
  const resolved = selected === "system" ? system : selected
  return { selected, resolved, choices: catalog.choices, messages: catalog.messages[resolved] ?? {} }
}

type Substitutions = Record<string, string | number>
function translate(messages: Record<string, string>, text: string, values?: Substitutions) {
  const translated = Object.hasOwn(messages, text) ? messages[text] : text
  return values ? translated.replace(/\{([A-Za-z]+)\}/g, (match, key) => Object.hasOwn(values, key) ? String(values[key]) : match) : translated
}

export function useDesktopInterfaceLanguage(native: DesktopBridge | undefined) {
  const [language, setLanguage] = useState<DesktopInterfaceLanguage>()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState("")
  const inFlight = useRef(false)

  useEffect(() => {
    let active = true
    if (!native) {
      if (!portable) return
      const refresh = () => {
        void import("../desktop/interface-languages.json").then(({ default: catalog }) => {
          if (active) setLanguage(portableLanguage(catalog, readWorkspacePreference(languageKey)))
        }).catch(() => { if (active) setError("Could not load the interface language.") })
      }
      refresh()
      window.addEventListener("languagechange", refresh)
      return () => { active = false; window.removeEventListener("languagechange", refresh) }
    }
    let received = false
    const receive = (event: WindowEventMap["native-sdk:jard-interface-language"]) => {
      received = true
      setLanguage(event.detail)
    }
    window.addEventListener("native-sdk:jard-interface-language", receive)
    void native.request("interfaceLanguage", { action: "status" }).then(value => {
      if (active && !received) setLanguage(value)
    }).catch(() => { if (active && !received) setError("Could not load the interface language.") })
    return () => { active = false; window.removeEventListener("native-sdk:jard-interface-language", receive) }
  }, [native])

  const locale = language?.resolved ?? "en"
  useEffect(() => { document.documentElement.lang = locale }, [locale])
  useEffect(() => {
    const root = document.documentElement
    const scale = language?.textScale ?? Number(root.dataset.jaroTextScale)
    if (!Number.isFinite(scale) || scale <= 0 || scale === 100) return
    const previous = root.style.fontSize
    root.style.fontSize = Math.min(225, Math.max(80, scale)) + "%"
    return () => { root.style.fontSize = previous }
  }, [language?.textScale])

  async function selectLanguage(selected: string) {
    if ((!native && !portable) || inFlight.current) return
    inFlight.current = true
    setPending(true)
    setError("")
    try {
      if (native) {
        setLanguage(await native.request("interfaceLanguage", { action: "set", selected }))
      } else {
        const { default: catalog } = await import("../desktop/interface-languages.json")
        const next = portableLanguage(catalog, selected)
        writeWorkspacePreference(languageKey, next.selected)
        setLanguage(next)
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not change the interface language.")
    } finally {
      inFlight.current = false
      setPending(false)
    }
  }

  const t = (source: string, values?: Substitutions) => translate(language?.messages ?? {}, source, values)
  return { language, locale, pending, error, t, selectLanguage }
}

export const InterfaceLanguage = createContext<ReturnType<typeof useDesktopInterfaceLanguage>>({
  language: undefined, locale: "en", pending: false, error: "", t: (source, values) => translate({}, source, values),
  selectLanguage: async () => {},
})

export function useInterfaceLanguage() { return useContext(InterfaceLanguage) }

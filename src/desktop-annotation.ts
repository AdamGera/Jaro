import { copyFetchedText } from "./clipboard"
import type { DesktopBridge } from "./desktop"

export const canRevealPortableAnnotation = document.documentElement.hasAttribute("data-jaro-portable-workspace")
  && document.documentElement.hasAttribute("data-jaro-desktop-client")

export async function copySavedAnnotation(id: string, native?: DesktopBridge) {
  if (native) return native.request("copyAnnotation", { id })
  await copyFetchedText(`/api/sessions/${encodeURIComponent(id)}/annotation-context`, "Could not copy the annotation.")
  return { includedImage: false }
}

export async function revealSavedAnnotation(id: string, native?: DesktopBridge) {
  if (native) {
    await native.request("revealSessionMedia", { id, annotation: true })
    return
  }
  const response = await fetch(`/api/portable/annotations/${encodeURIComponent(id)}/reveal`, { method: "POST" })
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(typeof body?.detail === "string" ? body.detail : "Could not show the annotation in its folder.")
  }
}

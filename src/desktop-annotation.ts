import { copyFetchedText } from "./clipboard"
import { revealPortableFile, type DesktopBridge } from "./desktop"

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
  await revealPortableFile("annotations", id, "Could not show the annotation in its folder.")
}

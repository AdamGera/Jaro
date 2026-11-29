export async function writeClipboardItem(mime: string, contents: Promise<Blob>) {
  let readError: unknown
  void contents.catch(error => { readError = error })
  try {
    await navigator.clipboard.write([new ClipboardItem({ [mime]: contents })])
  } catch (error) {
    throw readError ?? error
  }
}

export async function copyFetchedText(url: string, fallbackError: string) {
  async function readText() {
    const response = await fetch(url, { cache: "no-store" })
    if (!response.ok) {
      const body = await response.json().catch(() => null)
      throw new Error(typeof body?.detail === "string" ? body.detail : fallbackError)
    }
    return response.text()
  }

  if (typeof ClipboardItem !== "undefined" && typeof navigator.clipboard?.write === "function") {
    // WebKit requires the clipboard operation to start during the click.
    const contents = readText().then(text => new Blob([text], { type: "text/plain" }))
    await writeClipboardItem("text/plain", contents)
  } else if (typeof navigator.clipboard?.writeText === "function") {
    await navigator.clipboard.writeText(await readText())
  } else {
    throw new Error(fallbackError)
  }
}

#!/usr/bin/env node
// Run after the frontend build with playwright-core and Chrome available.
const assert = require("node:assert/strict")
const fs = require("node:fs")
const http = require("node:http")
const path = require("node:path")
const { chromium } = require("playwright-core")

const dist = process.argv[2] || path.resolve(__dirname, "../../dist")
const empty = { type: "doc", content: [{ type: "paragraph" }] }
const session = {
  id: "157362ac-490f-423c-958b-b1c257804256", name: "Browser recording", duration: 1.2, processed: 1.2,
  created: "2026-11-29T07:00:00Z", status: "complete", recording: true, languageHints: ["en"],
  personalNotes: { revision: 0, document: empty },
  transcript: { text: "A recorded line.", segments: [], words: [], durationSeconds: 1.2,
    detectedLanguages: ["en"], speakerActivity: null },
}

async function check(browser, origin, late) {
  const page = await browser.newPage({ viewport: { width: 1200, height: 840 } })
  page.setDefaultTimeout(8000)
  let acceptAudio
  const upload = new Promise(resolve => { acceptAudio = resolve })
  try {
    const errors = [], edits = [], reservations = []
    const text = late ? "An edit while the browser uploaded the audio." : "The first edit after Stop."
    page.on("pageerror", error => errors.push(error.message))
    await page.route("**/*", async route => {
      const request = route.request()
      const { pathname } = new URL(request.url())
      if (!pathname.startsWith("/api/")) {
        return route.fulfill({ path: path.join(dist, pathname === "/" ? "index.html" : pathname) })
      }
      if (pathname === "/api/status") {
        return route.fulfill({ json: { status: "ready", languages: [], diarization: false } })
      }
      if (pathname.endsWith("/stream")) return route.fulfill({ status: 204 })
      if (pathname === "/api/transcribe-file") {
        if (late) await upload
        return route.fulfill({ body: '{"done":true}\n',
          headers: { "X-Session-ID": session.id, "Content-Type": "application/x-ndjson" } })
      }
      if (pathname.startsWith("/api/personal-note-drafts/")) {
        if (pathname.endsWith("/reserve")) reservations.push(pathname)
        return route.fulfill({ json: { revision: 1, document: empty, promoted: false } })
      }
      if (pathname === `/api/sessions/${session.id}`) return route.fulfill({ json: session })
      if (pathname === `/api/sessions/${session.id}/personal-notes` && request.method() === "PUT") {
        const edit = request.postDataJSON()
        edits.push(edit)
        return edit.revision === 0 ? route.fulfill({ json: { revision: 1 } }) : route.fulfill({ status: 409 })
      }
      return route.fulfill({ json: [] })
    })
    await page.goto(origin)
    await page.getByRole("button", { name: "Record", exact: true }).click()
    const notes = page.getByRole("tab", { name: "My Notes", exact: true })
    await notes.click()
    const field = page.getByRole("textbox", { name: "My notes", exact: true })
    await page.waitForFunction(() => document.querySelector(".personal-note-document")?.contentEditable === "true")
    assert.equal(reservations.length, 1)
    const written = page.waitForResponse(response => response.request().method() === "PUT" && response.url().endsWith("/personal-notes"))
    const uploading = late ? page.waitForRequest(request => new URL(request.url()).pathname === "/api/transcribe-file") : null
    void written.catch(() => {})
    void uploading?.catch(() => {})
    await page.getByRole("button", { name: /Stop/ }).click()
    if (late) {
      await uploading
      const staged = page.waitForResponse(response => response.request().method() === "PUT" &&
        response.url().includes("/personal-note-drafts/"))
      await field.fill(text)
      assert.equal((await staged).status(), 200)
      await page.waitForFunction(text => !JSON.stringify(localStorage).includes(text), text)
      acceptAudio()
    }
    await page.getByRole("heading", { name: session.name }).waitFor()
    assert.equal(await notes.getAttribute("aria-selected"), "true")
    if (late) assert.equal(await field.innerText(), text)
    else await field.fill(text)
    assert.equal((await written).status(), 200)
    assert.equal(edits.length, 1)
    assert.equal(edits[0].document.content[0].content[0].text, text)
    assert.deepEqual(errors, [])
  } finally {
    acceptAudio()
    await page.close()
  }
}

async function run() {
  // Chrome's audio worklet fetch can bypass Playwright's page routes.
  const worklet = fs.readFileSync(path.join(dist, "capture-worklet.js"))
  const server = http.createServer((request, response) => {
    if (request.url !== "/capture-worklet.js") {
      response.writeHead(404).end()
      return
    }
    response.writeHead(200, { "Content-Type": "text/javascript" }).end(worklet)
  })
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve))
  let browser
  try {
    browser = await chromium.launch({
      executablePath: process.env.CHROME_BIN || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
      args: ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream", "--mute-audio"],
    })
    const origin = `http://127.0.0.1:${server.address().port}`
    await check(browser, origin, false)
    await check(browser, origin, true)
    console.log("Browser recording preserved My Notes and saved first and late edits.")
  } finally {
    await browser?.close()
    server.close()
  }
}

run().catch(error => { console.error(error); process.exitCode = 1 })

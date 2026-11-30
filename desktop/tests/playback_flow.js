// This script runs only inside a disposable fixture. The host supplies real mouse events.
(async () => {
  const token = new URL(document.currentScript.src).searchParams.get("token")
  const results = {}
  let lastClick
  document.addEventListener("click",event=>{lastClick={target:event.target.outerHTML.slice(0,120),trusted:event.isTrusted}},true)
  const one = selector => document.querySelector(selector)
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
  async function until(read, label) {
    for (let i=0; i<120; i++) {
      const value=read()
      if (value) return value
      await sleep(50)
    }
    throw Error(label)
  }
  async function click(selector, fraction=.5) {
    const target=await until(() => one(selector) && !one(selector).disabled && one(selector), "Missing "+selector)
    target.scrollIntoView({block:"nearest",inline:"nearest"})
    await new Promise(requestAnimationFrame)
    const r=target.getBoundingClientRect()
    const x=r.left+fraction*r.width, y=r.top+r.height/2
    if (!target.contains(document.elementFromPoint(x,y))) throw Error("Obscured "+selector)
    let pressed=false
    const track=e=>{ pressed=e.isTrusted }
    target.addEventListener("click",track,{once:true})
    window.qaPoint=[x,y]
    await until(()=>pressed,"Trusted click never arrived at "+selector)
  }
  const audio=()=>one("audio")
  const viewer=()=>one(".audio-launcher")?.getAttribute("aria-expanded")==="true"
  const levels=()=>[...document.querySelectorAll(".playback-wave i")].map(el=>parseFloat(el.style.getPropertyValue("--level")))
  async function seekAndShow(selector, seconds, label) {
    await click(selector)
    await until(()=>viewer() && !audio().paused && Math.abs(audio().currentTime-seconds)<.75,label+" opens player and seeks to "+seconds)
    results[label]=+audio().currentTime.toFixed(2)
  }
  async function close() {
    if (viewer()) await click(".audio-launcher")
    await until(()=>!viewer(),"Collapse audio viewer")
  }
  // Silence only the hardware destination. The media, analyser and waveform still receive the fixture signal.
  const connect=AudioNode.prototype.connect
  AudioNode.prototype.connect=function(target,...args) {
    if (target instanceof AudioDestinationNode) {
      const silent=this.context.createGain()
      silent.gain.value=0
      connect.call(silent,target)
      return connect.call(this,silent,...args)
    }
    return connect.call(this,target,...args)
  }
  try {
    if (window.jardDesktop) {
      const dictation = await window.jardDesktop.request("systemDictation", { action: "status" }).catch(() => null)
      if (dictation?.onboarding && !["done", "later"].includes(dictation.onboarding)) {
        const later = await until(() => [...document.querySelectorAll(".dictation-tour button")].find(
          button => button.textContent.trim() === "Set up later"), "First-run deferral")
        later.click()
        await until(() => !document.querySelector(".dictation-tour"), "Tour dismissed")
      }
    }
    if (!one(".session-heading h1")) {
      await until(() => one(".library-open")?.disabled === false, "Saved session can open while processing")
      await click(".library-open")
    }
    await until(()=>audio()?.readyState>=1,"Audio metadata")
    const overviewTab = '[role="tab"][id$="-trigger-overview"]'
    if (!one(overviewTab)) {
      // Transition the open processing session to complete without reloading or switching sessions.
      await until(() => one('.session-heading [data-status="processing"]'), "Processing session title and status")
      await click('[role="tab"][id$="-trigger-notes"]')
      const editor = '.personal-note-document[contenteditable="true"]'
      await click(editor)
      const documentBeforeCompletion = one(editor)
      const note = "Keep this note when transcription finishes."
      if (!document.execCommand("insertText", false, note)) throw Error("Could not enter the processing note")
      await fetch("/__parity/complete",{method:"POST",headers:{"x-parity-token":token}})
      await until(()=>one(overviewTab) && audio()?.readyState>=1,"Audio ready after completion transition")
      await until(() => one('[role="tab"][data-state="active"]')?.textContent === "My Notes" &&
        one(editor) === documentBeforeCompletion && one(editor).textContent.includes(note), "My Notes stays open through completion")
      await until(() => [...document.querySelectorAll('[role="status"]')].some(node => node.textContent === "Saved locally"),
        "Processing note saved after completion")
      const session = new URL(location.href).searchParams.get("session")
      const savedNotes = await fetch(`/api/sessions/${session}/personal-notes`).then(response => response.json())
      if (!JSON.stringify(savedNotes.document).includes(note)) throw Error("Processing note was not persisted")
      results.notesAfterCompletion = true
      await click(".audio-launcher")
      await click('.play-button[aria-label="Play"]')
      await until(()=>!audio().paused && audio().currentTime>.25 && Math.max(...levels().filter(Number.isFinite),0)>.45,"Immediate playback after completion")
      results.afterCompletion=+audio().currentTime.toFixed(2)
      await close()
    }
    const toolbar = ".workspace-actions .session-toolbar-slot"
    await click('[role="tab"][id$="-trigger-overview"]')
    await until(() => one(toolbar + ' button[aria-label="Copy overview"]') &&
      one(toolbar + ' button[aria-label="Regenerate overview"]') &&
      one(toolbar + ' button[aria-label="Edit overview"]'), "Overview tools in the top toolbar")
    results.overviewToolbar = true
    await click('[role="tab"][id$="-trigger-timeline"]')
    await until(() => one(toolbar + ' button[aria-label="Regenerate timeline"]'), "Timeline tool in the top toolbar")
    results.timelineToolbar = true
    let section = ""
    let refuseCopy = true
    const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard")
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
      async writeText(text) { if (refuseCopy) throw Error("Fixture denied clipboard access"); section = text }
    } })
    const copyControls = '.topic-list li:nth-child(2) .topic-copy'
    await click(copyControls)
    await until(() => one(".topic-copy-error")?.textContent === "Could not copy the section.", "Copy reports denial")
    refuseCopy = false
    await click(copyControls)
    await until(() => one(".topic-list li:nth-child(2) [role=status]")?.textContent === "Copied", "Copy settles")
    if (!section.startsWith("## Recording controls\n\nKeep the source selector") ||
        !section.includes("**0:35 Speaker A**  For the next build") || !section.endsWith("Good.") ||
        section.includes("We will review")) throw Error("Unexpected second chapter: " + section)
    await click('.topic-list li:nth-child(3) .topic-copy')
    if (!section.startsWith("## Friday review") || !section.includes("**1:17 Speaker A**  We will review") ||
        section.includes("Good.")) throw Error("Unexpected third chapter: " + section)
    if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard)
    else Reflect.deleteProperty(navigator, "clipboard")
    if (viewer()) throw Error("Copy started playback")
    results.chapterCopy = true
    await seekAndShow('.topic-list button',0,"chapter")
    const painted=()=>[...document.querySelectorAll(".playback-wave i")].map(el=>el.getBoundingClientRect().height)
    const loud=await until(()=>{
      const samples=levels()
      return samples.length===5 && Math.max(...samples)>.45 && samples
    },"Voice registers on waveform")
    const loudPixels=painted()
    await until(()=>audio().currentTime>2.6 && audio().currentTime<3.8 &&
      Math.max(...levels())<Math.max(...loud)*.4,"Waveform settles over digital silence")
    const silencePixels=painted()
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches &&
        Math.max(...silencePixels)>=Math.max(...loudPixels)*.5) throw Error("Painted bars ignore audio levels")
    results.waveform={voice:loud,silence:levels(),voicePixels:loudPixels,silencePixels}
    await close()
    const closedAt=audio().currentTime
    await until(()=>audio().currentTime>closedAt+.25 && !viewer(),"Manual collapse lasts while audio advances")
    await seekAndShow('.topic-list li:nth-child(2) button',35,"newSeekDuringPlayback")
    await close()
    await click('[role="tab"][id$="-trigger-transcript"]')
    await until(() => one(toolbar + ' button[aria-label="Copy transcript"]'), "Copy transcript in the top toolbar")
    await click(toolbar + ' button[aria-label="Search transcript"]')
    await until(() => one(toolbar + ' input[aria-label="Search transcript"]'), "Transcript search opens in the top toolbar")
    await click(toolbar + ' button[aria-label="Close search"]')
    results.transcriptToolbar = true
    await seekAndShow('.speaker-heading button[aria-label*="0:17"]',17,"turn")
    await close()
    await seekAndShow('.transcript-word[data-word="1"]',17/15,"word")
    await close()
    await click(".audio-launcher")
    await click('[role="tab"][id$="-trigger-analytics"]')
    await click('.play-button[aria-label="Pause"]')
    await until(()=>audio().paused && one(".audio-launcher").dataset.playing==="false","Pause settles waveform")
    if ([...document.querySelectorAll(".playback-wave i")].some(el=>getComputedStyle(el).transform!=="none")) {
      throw Error("Paused wave is still animated")
    }
    const atSwitch=audio().currentTime
    const picker=one(".session-audio-source select")
    picker.value="mic"
    picker.dispatchEvent(new Event("change",{bubbles:true}))
    await until(()=>audio().src.endsWith("?track=mic") && audio().readyState>=1 &&
      Math.abs(audio().currentTime-atSwitch)<.1 && audio().paused,"Switch to microphone at the same paused timestamp")
    await click('.play-button[aria-label="Play"]')
    await until(()=>!audio().paused && viewer() && one(".audio-launcher").dataset.playing==="true","Play button resumes")
    picker.value="system"
    picker.dispatchEvent(new Event("change",{bubbles:true}))
    await until(()=>audio().src.endsWith("?track=system") && audio().readyState>=1 &&
      !audio().paused && audio().currentTime>=atSwitch-.1,"Switch to Mac audio and continue playback")
    results.playbackSources=true
    await click('.play-button[aria-label="Pause"]')
    await close()
    await click(".timeline-overlay input",.65)
    await until(()=>audio().paused && !viewer() && Math.abs(audio().currentTime-62.4)<2,"Analytics scrub seeks silently")
    results.scrub=+audio().currentTime.toFixed(2)
    await click(".chat-launcher")
    await seekAndShow(".chat-citation",35,"citation")
    await until(()=>one('[role="tab"][data-state="active"]')?.textContent==="Transcript","Citation returns to transcript")
    audio().currentTime=audio().duration-.18
    await until(()=>audio().ended && one(".audio-launcher").dataset.playing==="false","Natural end resets waveform")
    results.ended=true
    await report({frames:results,viewport:[innerWidth,innerHeight],desktop:!!window.jardDesktop})
  } catch(error) {
    await report({error:String(error),completed:results,lastClick,media:audio() && {time:audio().currentTime,paused:audio().paused,error:audio().error?.message},levels:levels(),body:document.body.innerText.slice(-650)})
  }
  async function report(value) {
    await fetch("/__parity/report",{method:"POST",headers:{"x-parity-token":token,"content-type":"application/json"},body:JSON.stringify(value)})
  }
})()

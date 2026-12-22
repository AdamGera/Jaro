import { useEffect, useRef, useState, type RefObject } from "react"
import { useInterfaceLanguage } from "@/interface-language"
import { Button } from "./ui/button"

// x, y, width and height in percent, source times in ms, then mask or highlight.
type Layer = [number, number, number, number, number, number, number]
export const originalVideo = {
  layers: [] as Layer[],
  volume: 100, mic: 100, system: 100, zoom: 100, x: 50, y: 50, saturation: 100, brightness: 0,
  maskX: 0, maskY: 0, maskWidth: 0, maskHeight: 0, maskStart: 0, maskEnd: 0, corner: 0, size: 25, recordedCamera: 0,
}
export type VideoEdits = typeof originalVideo

export function clipEffects(value: VideoEdits, clip: { startMs: number; endMs: number }): VideoEdits {
  const layers: Layer[] = []
  for (const [x, y, w, h, from, to, style] of value.layers) {
    const a = Math.max(from, clip.startMs), b = Math.min(to, clip.endMs)
    if (a < b) layers.push([x, y, w, h, a, b, style])
  }
  return { ...value, layers }
}

type Props = {
  id: string
  player: RefObject<HTMLVideoElement | null>
  clip: { startMs: number; endMs: number }
  value: VideoEdits
  onChange: (value: VideoEdits) => void
  busy: boolean
}

// Only draw new decoded frames. A paused player has no timer or animation loop.
function FramePreview({ player, value }: Pick<Props, "player" | "value">) {
  const canvas = useRef<HTMLCanvasElement>(null)
  useEffect(() => {
    const node = canvas.current, source = player.current
    const ctx = node?.getContext("2d")
    if (!node || !source || !ctx) return
    let request = 0
    function draw() {
      if (!node || !source || !ctx || source.readyState < 2 || !source.videoWidth) return
      const { videoWidth: width, videoHeight: height } = source
      const scale = Math.min(1, 820 / width, 460 / height)
      const w = Math.round(width * scale), h = Math.round(height * scale)
      if (node.width !== w || node.height !== h) { node.width = w; node.height = h }
      const cw = width * 100 / value.zoom, ch = height * 100 / value.zoom
      ctx.filter = `saturate(${value.saturation}%) brightness(${100 + value.brightness}%)`
      ctx.drawImage(source, (width - cw) * value.x / 100, (height - ch) * value.y / 100, cw, ch, 0, 0, w, h)
      ctx.filter = "none"
      if (value.corner) {
        const size = value.size / 100, pad = Math.min(w, h) / 40
        const x = value.corner % 2 ? pad : w * (1 - size) - pad
        const y = value.corner < 3 ? pad : h * (1 - size) - pad
        ctx.fillStyle = "#142032cf"
        ctx.fillRect(x, y, w * size, h * size)
        ctx.fillStyle = "#fff"
        ctx.textAlign = "center"
        ctx.fillText("Camera", x + w * size / 2, y + h * size / 2 + 4, w * size)
      }
      const at = source.currentTime * 1000
      for (const [x, y, width, height, from, to, style] of value.layers) {
        if (at < from || at > to) continue
        const left = w * x / 100, top = h * y / 100, dx = w * width / 100, dy = h * height / 100
        if (style) {
          ctx.strokeStyle = "#ff0"
          ctx.lineWidth = Math.min(dx, dy, Math.max(1, 4 * scale))
          const inset = ctx.lineWidth / 2
          ctx.strokeRect(left + inset, top + inset, dx - 2 * inset, dy - 2 * inset)
        } else {
          ctx.fillStyle = "#000"
          ctx.fillRect(left, top, dx, dy)
        }
      }
      if (value.maskWidth && at >= value.maskStart && at <= value.maskEnd) {
        ctx.fillStyle = "#000"
        ctx.fillRect(w * value.maskX / 100, h * value.maskY / 100, w * value.maskWidth / 100, h * value.maskHeight / 100)
      }
    }
    const next = () => { draw(); request = source.requestVideoFrameCallback(next) }
    draw()
    if (source.requestVideoFrameCallback) request = source.requestVideoFrameCallback(next)
    source.addEventListener("seeked", draw)
    source.addEventListener("loadeddata", draw)
    if (!request) source.addEventListener("timeupdate", draw)
    return () => {
      if (request) source.cancelVideoFrameCallback(request)
      source.removeEventListener("seeked", draw)
      source.removeEventListener("loadeddata", draw)
      source.removeEventListener("timeupdate", draw)
    }
  }, [player, value])
  return <canvas ref={canvas} aria-label="Edited frame preview" />
}

export function VideoEditor({ id, player, clip, value, onChange, busy }: Props) {
  const { t } = useInterfaceLanguage()
  const [tracks, setTracks] = useState<{ audio: boolean; split: boolean; camera?: boolean }>()
  useEffect(() => {
    const controller = new AbortController()
    void fetch(`/api/sessions/${id}/video-info`, { signal: controller.signal }).then(async response => {
      if (response.ok) setTracks(await response.json())
    }).catch(() => {})
    return () => controller.abort()
  }, [id])
  function slider(label: string, key: Exclude<keyof VideoEdits, "layers">, min: number, max: number, time = false) {
    return <label>{t(label)}
      <input type="range" aria-label={t(label)} value={value[key]} min={min} max={max}
        onChange={event => {
          const number = event.currentTarget.valueAsNumber
          onChange({ ...value, [key]: number })
          if (time && player.current) { player.current.pause(); player.current.currentTime = number / 1000 }
        }} />
      <span>{time ? (value[key] / 1000).toFixed(2) + "s" : value[key] + "%"}</span>
    </label>
  }
  function addLayer(style: number) {
    const layer: Layer = [10, 10, 25, 15, clip.startMs, clip.endMs, style]
    onChange({ ...value, layers: [...value.layers, layer] })
  }
  function effect(layer: Layer, index: number) {
    function control(label: string, key: number, min: number, max: number) {
      return <label>{t(label)}
        <input type="range" value={layer[key]} min={min} max={max} disabled={min === max}
          onChange={event => {
            const next: Layer = [...layer]
            next[key] = event.currentTarget.valueAsNumber
            onChange({ ...value, layers: value.layers.with(index, next) })
            if (key >= 4 && player.current) { player.current.pause(); player.current.currentTime = next[key] / 1000 }
          }} />
        <span>{key >= 4 ? (layer[key] / 1000).toFixed(2) + "s" : layer[key] + "%"}</span>
      </label>
    }
    return <details key={index}>
      <summary>{index + 1}. {t(layer[6] ? "Highlight" : "Black mask")}</summary>
      {(layer[4] >= clip.endMs || layer[5] <= clip.startMs) && <p>{t("Outside the selected clip")}</p>}
      {control("Left", 0, 0, 100 - layer[2])}
      {control("Top", 1, 0, 100 - layer[3])}
      {control("Width", 2, 1, 100 - layer[0])}
      {control("Height", 3, 1, 100 - layer[1])}
      {control("From", 4, 0, layer[5] - 1)}
      {control("To", 5, layer[4] + 1, Math.max(clip.endMs, layer[5], Math.floor((player.current?.duration || 0) * 1000)))}
      <Button type="button" size="sm" variant="outline" disabled={!index} onClick={() => {
        const layers = [...value.layers]
        layers.splice(index - 1, 2, layer, layers[index - 1])
        onChange({ ...value, layers })
      }}>{t("Move up")}</Button>
      <Button type="button" size="sm" variant="outline" onClick={() =>
        onChange({ ...value, layers: value.layers.filter((_, i) => i !== index) })
      }>{t("Remove")}</Button>
    </details>
  }
  return <fieldset className="video-edits" disabled={busy}>
    <legend>{t("Edit video")}</legend>
    <FramePreview value={value} player={player} />
    <p>{t("Use the player above to seek. The preview shows the framing and mask. Audio changes apply on export.")}</p>
    {tracks?.audio && slider("Volume", "volume", 0, 200)}
    {tracks?.split && <>{slider("Microphone", "mic", 0, 200)}{slider("Computer audio", "system", 0, 200)}</>}
    {slider("Zoom", "zoom", 100, 400)}
    {value.zoom !== 100 && <>{slider("Horizontal focus", "x", 0, 100)}{slider("Vertical focus", "y", 0, 100)}</>}
    {slider("Saturation", "saturation", 0, 200)}
    {slider("Brightness", "brightness", -50, 50)}
    {tracks?.camera && <p>{t("The original contains a separate camera track. Edited exports include only the overlay you select.")}</p>}
    <label>{t("Camera overlay")}
      <select aria-label={t("Camera overlay")} value={value.corner}
        onChange={event => onChange({ ...value, corner: Number(event.target.value), recordedCamera: tracks?.camera ? 1 : 0 })}>
        {["Off", "Top left", "Top right", "Bottom left", "Bottom right"].map((label, index) =>
          <option key={label} value={index}>{t(label)}</option>)}
      </select>
    </label>
    {!!value.corner && <>
      {slider("Camera size", "size", 10, 50)}
      {tracks?.camera && <label>{t("Use recorded camera")}
        <input type="checkbox" checked={!!value.recordedCamera}
          onChange={event => onChange({ ...value, recordedCamera: Number(event.target.checked) })} />
      </label>}
      {!value.recordedCamera && <p>{t("Choose an MP4 or MOV when saving. The videos share a start time. Camera audio is excluded.")}</p>}
    </>}
    {value.layers.map(effect)}
    <Button type="button" size="sm" variant="outline" disabled={value.layers.length >= 12} onClick={() => addLayer(0)}>{t("Add mask")}</Button>
    <Button type="button" size="sm" variant="outline" disabled={value.layers.length >= 12} onClick={() => addLayer(1)}>{t("Add highlight")}</Button>
    <label>{t("Black mask")}
      <input type="checkbox" checked={!!value.maskWidth} onChange={event => onChange({
        ...value, maskX: 0, maskY: 0, maskWidth: event.target.checked ? 30 : 0, maskHeight: 20,
        maskStart: clip.startMs, maskEnd: clip.endMs,
      })} />
    </label>
    {!!value.maskWidth && <>
      {slider("Left", "maskX", 0, 100 - value.maskWidth)}
      {slider("Top", "maskY", 0, 100 - value.maskHeight)}
      {slider("Width", "maskWidth", 1, 100 - value.maskX)}
      {slider("Height", "maskHeight", 1, 100 - value.maskY)}
      {slider("Mask start", "maskStart", clip.startMs, value.maskEnd - 1, true)}
      {slider("Mask end", "maskEnd", value.maskStart + 1, clip.endMs, true)}
    </>}
    <Button type="button" size="sm" variant="outline" onClick={() => onChange(originalVideo)}>{t("Reset edits")}</Button>
  </fieldset>
}

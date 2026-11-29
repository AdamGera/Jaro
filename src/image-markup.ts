type Point = { x: number; y: number }
type Size = { width: number; height: number }

export type MarkupTool = "pen" | "arrow" | "rectangle" | "text"
export type ImageStroke = { kind: "pen"; points: Point[] } | { kind: "arrow" | "rectangle"; from: Point; to: Point }
export type ImageMark = ImageStroke | { kind: "text"; at: Point; text: string }

const INK = "#ff6638"
const OUTLINE = "#1b1110"
const MAX_POINTS = 1024

export function extendImageStroke(stroke: ImageStroke, at: Point): ImageStroke {
  if (stroke.kind !== "pen") return { ...stroke, to: at }
  const last = stroke.points[stroke.points.length - 1]
  if (Math.hypot(at.x - last.x, at.y - last.y) < .5) return stroke
  const points = stroke.points.length < MAX_POINTS ? stroke.points : stroke.points.slice(0, -1)
  return { ...stroke, points: [...points, at] }
}

export function isCompleteImageStroke(stroke: ImageStroke, size: Size) {
  if (stroke.kind === "pen") return true
  const dx = Math.abs(stroke.to.x - stroke.from.x)
  const dy = Math.abs(stroke.to.y - stroke.from.y)
  const minimum = Math.max(2, Math.min(size.width, size.height) / 180)
  return stroke.kind === "arrow" ? Math.hypot(dx, dy) >= minimum : dx >= minimum && dy >= minimum
}

// The canvas holds both the preview and the exported pixels.
export function drawImageMark(context: CanvasRenderingContext2D, mark: ImageMark, size: Size) {
  const edge = Math.min(size.width, size.height)
  const width = Math.max(1.5, edge / 160)
  context.save()
  context.lineCap = "round"
  context.lineJoin = "round"
  context.fillStyle = INK

  if (mark.kind === "text") {
    const fontSize = Math.min(size.height, Math.max(9, edge / 32))
    const padding = Math.min(width, size.width / 4)
    const right = mark.at.x > size.width * .65
    const x = Math.max(padding, Math.min(mark.at.x, size.width - padding))
    const y = Math.min(mark.at.y, Math.max(0, size.height - fontSize * 1.2))
    const available = Math.max(1, right ? x - padding : size.width - x - padding)
    context.font = `600 ${fontSize}px system-ui, sans-serif`
    context.textAlign = right ? "right" : "left"
    context.textBaseline = "top"
    const letter = mark.text.match(/\p{Letter}/u)?.[0] ?? ""
    context.direction = /[\p{Script=Arabic}\p{Script=Hebrew}]/u.test(letter) ? "rtl" : "ltr"
    context.strokeStyle = OUTLINE
    context.lineWidth = width
    context.strokeText(mark.text, x, y, available)
    context.fillText(mark.text, x, y, available)
  } else {
    context.beginPath()
    if (mark.kind === "pen") {
      const first = mark.points[0]
      context.moveTo(first.x, first.y)
      for (const point of mark.points) context.lineTo(point.x, point.y)
      if (mark.points.length === 1) {
        context.arc(first.x, first.y, width * .65, 0, Math.PI * 2)
        context.fill()
        context.restore()
        return
      }
    } else {
      const { from, to } = mark
      if (mark.kind === "rectangle") {
        context.rect(from.x, from.y, to.x - from.x, to.y - from.y)
      } else {
        const dx = to.x - from.x, dy = to.y - from.y
        const angle = Math.atan2(dy, dx)
        const head = Math.min(width * 4, Math.hypot(dx, dy) / 2)
        context.moveTo(from.x, from.y)
        context.lineTo(to.x, to.y)
        context.moveTo(to.x - Math.cos(angle - .5) * head, to.y - Math.sin(angle - .5) * head)
        context.lineTo(to.x, to.y)
        context.lineTo(to.x - Math.cos(angle + .5) * head, to.y - Math.sin(angle + .5) * head)
      }
    }
    context.strokeStyle = INK
    context.lineWidth = width
    context.stroke()
  }
  context.restore()
}

import type { ScreenArea } from "./portable-capture"

type Point = { x: number; y: number }
type Size = { width: number; height: number }

function clamp(value: number, min: number, max: number) {
  return Math.min(max, Math.max(min, value))
}

export function boundedImagePoint(point: Point, size: Size) {
  return {
    x: clamp(Math.round(point.x), 0, size.width),
    y: clamp(Math.round(point.y), 0, size.height),
  }
}

export function areaBetween(start: Point, end: Point): ScreenArea {
  return {
    x: Math.min(start.x, end.x), y: Math.min(start.y, end.y),
    width: Math.abs(end.x - start.x), height: Math.abs(end.y - start.y),
  }
}

export function adjustImageArea(area: ScreenArea, size: Size, key: string, resize: boolean): ScreenArea | undefined {
  const dx = key === "ArrowLeft" ? -8 : key === "ArrowRight" ? 8 : 0
  const dy = key === "ArrowUp" ? -8 : key === "ArrowDown" ? 8 : 0
  if (!dx && !dy) return undefined
  return resize ? {
    ...area,
    width: clamp(area.width + dx, 2, size.width - area.x),
    height: clamp(area.height + dy, 2, size.height - area.y),
  } : {
    ...area,
    x: clamp(area.x + dx, 0, size.width - area.width),
    y: clamp(area.y + dy, 0, size.height - area.height),
  }
}

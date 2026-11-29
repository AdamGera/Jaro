import type { ScreenArea } from "./portable-capture"

const MAX_BYTES = 512 * 1024

export async function galleryJpeg(image: ImageBitmap | HTMLCanvasElement, crop?: ScreenArea) {
  const { x, y, width, height } = crop ?? { x: 0, y: 0, width: image.width, height: image.height }
  const scale = Math.min(1, 1600 / Math.max(width, height))
  const canvas = document.createElement("canvas")
  canvas.width = Math.max(1, Math.round(width * scale))
  canvas.height = Math.max(1, Math.round(height * scale))
  const context = canvas.getContext("2d", { alpha: false })
  if (!context) throw new Error("Could not prepare the image.")
  context.fillStyle = "#fff"
  context.fillRect(0, 0, canvas.width, canvas.height)
  context.drawImage(image, x, y, width, height, 0, 0, canvas.width, canvas.height)
  for (const quality of [.9, .68, .46, .28]) {
    const blob = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, "image/jpeg", quality))
    if (blob && blob.size <= MAX_BYTES) return blob
  }
  throw new Error("This image is too large after compression.")
}

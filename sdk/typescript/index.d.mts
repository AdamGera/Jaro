export class JardSDKError extends Error {
  constructor(code: string, message: string, status?: number)
  readonly code: string
  readonly status?: number
}

export type RequestOptions = { signal?: AbortSignal }
export type TranscriptionOptions = RequestOptions & { languages?: string[]; timeoutMs?: number }
export type SpeechModel = {
  id: string
  ready: boolean
  supportsLanguageDetection: boolean
  languages: { code: string; name: string }[]
}
export type JardClient = {
  readonly pid: number
  readonly apiVersion: number
  health(options?: RequestOptions): Promise<{ status: "loading" | "ready" | "error" | "stopping"; model: string }>
  capabilities(options?: RequestOptions): Promise<{
    apiVersion: number; transcription: boolean; serviceCapture: boolean; streams?: boolean
    maxUploadBytes: number; maxAudioSeconds: number
  }>
  models: { list(options?: RequestOptions): Promise<SpeechModel[]> }
  transcribe(audio: Uint8Array | ArrayBuffer, options?: TranscriptionOptions): Promise<{ transcript: string; durationMs: number }>
}

export type DesktopRecording = {
  readonly id: string
  readonly sampleRate: number
  levels: AsyncIterable<{ rmsDb: number; peakDb: number }>
  audio: AsyncIterable<Float32Array>
  finish(): Promise<{ transcript: string; durationMs: number }>
  cancel(): Promise<void>
}
export type PcmFormat = "s16le" | "f32le"
export type StreamSegment = { segment: number; startMs: number; endMs: number; text: string }
export type StreamResult = { transcript: string; segments: StreamSegment[]; durationMs: number }
export type StreamEvent = { type: "ready"; id: string; model: string; sampleRate: 16000; sampleFormat: PcmFormat; partials: boolean }
  | { type: "partial"; segment: number; stable: string; tentative: string }
  | ({ type: "segment" } & StreamSegment)
  | ({ type: "final" } & StreamResult)
  | { type: "error"; code: string; message: string }
  | { type: "cancelled" }
export type AudioStream = {
  readonly id: string
  readonly sampleRate: 16000
  readonly sampleFormat: PcmFormat
  readonly maxPacketBytes: number
  events: AsyncIterable<StreamEvent>
  push(pcm: Uint8Array | ArrayBuffer, options?: RequestOptions): Promise<void>
  finish(options?: RequestOptions): Promise<StreamResult>
  cancel(options?: RequestOptions): Promise<void>
}
export type DesktopJardClient = JardClient & {
  dictation: { start(options?: RequestOptions & { source?: string; languages?: string[] }): Promise<DesktopRecording> }
  streams: { start(options?: RequestOptions & { sampleFormat?: PcmFormat; languages?: string[] }): Promise<AudioStream> }
}
export function connect(options?: RequestOptions & { library?: string }): Promise<DesktopJardClient>
export type EmbeddedJardClient = JardClient & { close(): Promise<void> }
export type ModelPreparationProgress = { phase: "checking" | "loading" }
  | { phase: "installing"; completedBytes: number; totalBytes: number }
export function create(options?: RequestOptions & {
  command?: string[]; library?: string; startupTimeoutMs?: number
  prepare?: boolean | { from?: string; repair?: boolean }
  onProgress?: (progress: ModelPreparationProgress) => void
}): Promise<EmbeddedJardClient>

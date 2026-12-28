// voice-notify extension for Pi (@earendil-works/pi-coding-agent).
// Sends normalized JSONL events straight to voice-notifyd over its 0600 Unix socket
// (no subprocess spawn, 80 ms timeout, fails silently so turns are never interrupted).
import { closeSync, lstatSync, openSync, readFileSync, readSync } from "node:fs"
import { createConnection, type Socket } from "node:net"
import { homedir } from "node:os"
import { join as pathJoin } from "node:path"

interface PiLikeAPI {
  on(event: string, handler: (event: any, ctx?: any) => unknown): void
}

const SEND_TIMEOUT_MS = 80
const AGENT_NAME = "pi"
const MAX_TERN_PANE_ID = 9007199254740991n

function normalizeTernPane(raw: string | undefined): string | undefined {
  const trimmed = raw?.trim()
  if (!trimmed || !/^(0|[1-9]\d*)$/.test(trimmed)) return undefined
  try {
    const val = BigInt(trimmed)
    if (val < 0n || val > MAX_TERN_PANE_ID) return undefined
    return trimmed
  } catch {
    return undefined
  }
}
const QUESTION_TOOLS = new Set([
  "ask_user",
  "ask_user_question",
  "ask_user_choice",
  "question",
  "questionnaire",
  "plan_mode_question",
])

const inFlight = new Set<Promise<void>>()
const transcriptChildCache = new Map<string, boolean>()

function expandHome(raw: string): string {
  if (raw === "~") return homedir()
  if (raw.startsWith("~/")) return pathJoin(homedir(), raw.slice(2))
  return raw
}

function resolveSocketPath(): string {
  const envSock = process.env.VOICE_NOTIFY_SOCK?.trim()
  if (envSock) return expandHome(envSock)
  const envBase = process.env.VOICE_NOTIFY_BASE_DIR?.trim()
  if (envBase) return pathJoin(expandHome(envBase), "notify.sock")
  try {
    const cfg = readFileSync(pathJoin(homedir(), ".config", "voice-notify", "base_dir"), "utf8")
    const first = cfg.split(/\r?\n/)[0]?.trim()
    if (first) return pathJoin(expandHome(first), "notify.sock")
  } catch {}
  return pathJoin(homedir(), "Library", "Application Support", "voice-notify", "notify.sock")
}

function sendToDaemon(payload: Record<string, unknown>): void {
  const sockPath = resolveSocketPath()
  const uid = process.getuid?.()
  try {
    const st = lstatSync(sockPath)
    if (!st.isSocket()) return
    if (uid !== undefined && st.uid !== uid) return
  } catch {
    return
  }

  const enriched: Record<string, unknown> = { ...payload }
  if (process.env.VOICE_NOTIFY_DRY_RUN === "1") enriched.dry_run = true
  const sim = process.env.VOICE_NOTIFY_SIM_ROUTE?.trim()
  if (sim && (process.env.VOICE_NOTIFY_ALLOW_SIM === "1" || process.env.VOICE_NOTIFY_DRY_RUN === "1")) {
    enriched.sim_route = sim
  }
  const ternPane = normalizeTernPane(process.env.TERN_PANE)
  if (ternPane !== undefined) {
    enriched.tern_pane = ternPane
    const termProgram = process.env.TERM_PROGRAM?.trim()
    if (termProgram) enriched.term_program = termProgram
  }

  const line = JSON.stringify(enriched) + "\n"
  const p = new Promise<void>((resolve) => {
    let done = false
    let sock: Socket | null = null
    const finish = () => {
      if (done) return
      done = true
      clearTimeout(timer)
      try {
        sock?.destroy()
      } catch {}
      resolve()
    }
    const timer = setTimeout(finish, SEND_TIMEOUT_MS)
    try {
      sock = createConnection({ path: sockPath })
      sock.setNoDelay(true)
      sock.once("error", finish)
      sock.once("close", finish)
      sock.once("connect", () => {
        if (done || !sock) return finish()
        sock.on("data", (chunk) => {
          if (chunk.includes(0x0a)) finish()
        })
        sock.write(line)
      })
    } catch {
      finish()
    }
  })

  inFlight.add(p)
  p.finally(() => inFlight.delete(p))
}

function flushPending(timeoutMs = 250): Promise<void> {
  if (inFlight.size === 0) return Promise.resolve()
  return new Promise<void>((resolve) => {
    const timer = setTimeout(resolve, timeoutMs)
    Promise.all([...inFlight]).then(() => {
      clearTimeout(timer)
      resolve()
    })
  })
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

function firstString(...values: unknown[]): string {
  for (const v of values) {
    if (typeof v === "string" && v.trim()) return v.trim()
  }
  return ""
}

function sessionIdOf(event: Record<string, unknown>, ctx: Record<string, unknown>): string {
  const sm = asRecord(ctx.sessionManager)
  let fromManager = ""
  if (typeof sm.getSessionId === "function") {
    try {
      fromManager = String((sm.getSessionId as () => unknown).call(sm) ?? "")
    } catch {}
  }
  return firstString(fromManager, event.session_id, event.sessionId, "pi")
}

function transcriptFileOf(ctx: Record<string, unknown>): string {
  const sm = asRecord(ctx.sessionManager)
  if (typeof sm.getSessionFile !== "function") return ""
  try {
    return String((sm.getSessionFile as () => unknown).call(sm) ?? "")
  } catch {
    return ""
  }
}

function transcriptHeaderIsChild(path: string): boolean | null {
  let fd = -1
  try {
    fd = openSync(path, "r")
    const buf = Buffer.alloc(4096)
    const n = readSync(fd, buf, 0, buf.length, 0)
    if (n <= 0) return null
    const text = buf.subarray(0, n).toString("utf8")
    const nl = text.indexOf("\n")
    const line = (nl >= 0 ? text.slice(0, nl) : text).trim()
    if (!line) return null
    const header = JSON.parse(line) as Record<string, unknown>
    return Boolean(firstString(header.parentSession, header.parentSessionId))
  } catch {
    return null
  } finally {
    if (fd >= 0) {
      try {
        closeSync(fd)
      } catch {}
    }
  }
}

function shouldSuppress(ctx: Record<string, unknown>): boolean {
  // pi-subagents spawns headless child processes (`pi --mode json -p`): never alert for them.
  if (typeof ctx.mode === "string") {
    if (ctx.mode !== "tui") return true
  } else if (ctx.hasUI === false) {
    return true
  }
  const tpath = transcriptFileOf(ctx)
  if (!tpath) return false
  const cached = transcriptChildCache.get(tpath)
  if (cached !== undefined) return cached
  const child = transcriptHeaderIsChild(tpath)
  if (child === null) return false
  transcriptChildCache.set(tpath, child)
  return child
}

export default function voiceNotifyPi(pi: PiLikeAPI): void {
  const lastStopBySession = new Map<string, { err: string; aborted: boolean }>()
  const pendingQuestions = new Set<string>()
  let pendingPlan = false

  const clearPending = (_event?: unknown, ctx?: unknown) => {
    if (ctx !== undefined && shouldSuppress(asRecord(ctx))) return
    pendingQuestions.clear()
    pendingPlan = false
  }

  pi.on("session_start", clearPending)
  pi.on("before_agent_start", clearPending)
  pi.on("agent_start", clearPending)

  pi.on("agent_end", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (shouldSuppress(cx)) return
    let err = ""
    let aborted = false
    const messages = Array.isArray(ev.messages) ? ev.messages : []
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const msg = asRecord(messages[i])
      if (msg.role === "assistant") {
        if (msg.stopReason === "error") {
          err = firstString(msg.errorMessage, "error")
        }
        aborted = msg.stopReason === "aborted"
        break
      }
    }
    const sid = sessionIdOf(ev, cx)
    lastStopBySession.delete(sid)
    lastStopBySession.set(sid, { err, aborted })
    if (lastStopBySession.size > 64) {
      const oldest = lastStopBySession.keys().next().value
      if (oldest !== undefined) lastStopBySession.delete(oldest)
    }
  })

  pi.on("agent_settled", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (shouldSuppress(cx)) return
    const sid = sessionIdOf(ev, cx)
    const state = lastStopBySession.get(sid)
    lastStopBySession.delete(sid)
    const err = state?.err ?? ""
    const aborted = ev.aborted === true || state?.aborted === true
    // The user cancelled the run (Esc): nothing completed, so stay silent.
    if (aborted) return
    sendToDaemon({
      agent: AGENT_NAME,
      event: err ? "error" : "stop",
      session: sid,
    })
  })

  pi.on("tool_execution_start", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    const toolName = firstString(ev.toolName)
    if (!QUESTION_TOOLS.has(toolName)) return
    if (shouldSuppress(cx)) return
    const callId = firstString(ev.toolCallId, toolName)
    pendingQuestions.add(callId)
    sendToDaemon({
      agent: AGENT_NAME,
      event: "needs_input",
      session: sessionIdOf(ev, cx),
    })
  })

  pi.on("tool_execution_end", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (shouldSuppress(cx)) return
    const callId = firstString(ev.toolCallId, ev.toolName)
    if (callId) pendingQuestions.delete(callId)
    if (ev.toolName !== "plan_mode_complete" || ev.isError) return
    const plan = firstString(asRecord(asRecord(ev.result).details).plan)
    if (!plan) return
    pendingPlan = true
    sendToDaemon({
      agent: AGENT_NAME,
      event: "needs_input",
      session: sessionIdOf(ev, cx),
    })
  })

  pi.on("ui_prompt_start", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (shouldSuppress(cx)) return
    if (pendingPlan) {
      pendingPlan = false
      return
    }
    if (pendingQuestions.size > 0) return
    sendToDaemon({
      agent: AGENT_NAME,
      event: ev.kind === "confirm" ? "permission_prompt" : "needs_input",
      session: sessionIdOf(ev, cx),
    })
  })

  pi.on("session_shutdown", () => {
    clearPending()
    lastStopBySession.clear()
    return flushPending(250)
  })
}

// voice-notify extension for OMP (@oh-my-pi/pi-coding-agent).
// Sends normalized JSONL events straight to voice-notifyd over its 0600 Unix socket
// (no subprocess spawn, 80 ms timeout, fails silently so turns are never interrupted).
import { lstatSync, readFileSync } from "node:fs"
import { createConnection, type Socket } from "node:net"
import { homedir } from "node:os"
import { join as pathJoin } from "node:path"

interface OmpLikeAPI {
  on(event: string, handler: (event: any, ctx?: any) => unknown): void
}

const SEND_TIMEOUT_MS = 80
const AGENT_NAME = "omp"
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

const inFlight = new Set<Promise<void>>()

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
  return firstString(fromManager, event.session_id, event.sessionId, "omp")
}

function isSubagent(ctx: Record<string, unknown>): boolean {
  return firstString(asRecord(ctx.agent).kind) === "sub"
}

function shouldSuppress(ctx: Record<string, unknown>): boolean {
  if (isSubagent(ctx)) return true
  if (typeof ctx.mode === "string" && ctx.mode !== "tui") return true
  if (ctx.hasUI === false) return true
  return false
}

export default function voiceNotifyOmp(omp: OmpLikeAPI): void {
  omp.on("session_stop", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (shouldSuppress(cx)) return
    const lastMsg = asRecord(ev.last_assistant_message)
    const isErr = lastMsg.stopReason === "error" || Boolean(firstString(lastMsg.errorMessage))
    sendToDaemon({
      agent: AGENT_NAME,
      event: isErr ? "error" : "stop",
      session: sessionIdOf(ev, cx),
    })
  })

  omp.on("tool_approval_requested", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (shouldSuppress(cx)) return
    sendToDaemon({
      agent: AGENT_NAME,
      event: "permission_prompt",
      session: sessionIdOf(ev, cx),
    })
  })

  omp.on("tool_execution_start", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (ev.toolName !== "ask" || shouldSuppress(cx)) return
    sendToDaemon({
      agent: AGENT_NAME,
      event: "needs_input",
      session: sessionIdOf(ev, cx),
    })
  })

  omp.on("tool_execution_end", (event, ctx) => {
    const ev = asRecord(event)
    const cx = asRecord(ctx)
    if (ev.toolName !== "write" || ev.isError || shouldSuppress(cx)) return
    const xdev = asRecord(asRecord(asRecord(ev.result).details).xdev)
    if (xdev.tool !== "propose") return
    sendToDaemon({
      agent: AGENT_NAME,
      event: "needs_input",
      session: sessionIdOf(ev, cx),
    })
  })

  omp.on("session_shutdown", () => flushPending(250))
}

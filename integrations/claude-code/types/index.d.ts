/** One reading of both copies: the one with the fix, and the same workload without it. */
export type Reading = { t: number; fix: number; same: number }

export type Call = { who: string; works: boolean | null }

export type Race = {
  id: string
  workload: string
  what?: string | null
  metric: string
  wants: 'up' | 'down'
  phase: string
  started: number
  ended?: number | null
  by?: string | null
  points: Reading[]
  readings: number
  calls: Call[]
  open: boolean
  called: boolean
  how_it_went: string[]
  verdict?: { outcome: string; words?: string | null; sentence?: string | null } | null
}

/** What `sniffdog-guard pulse` answers: read from this machine's own files. */
export type Pulse = {
  at: number
  cluster: string
  race: Race | null
  waiting: { id: string; where: string; what: string }[]
  timers: { id: string; left: number; where: string; what: string }[]
  standings: { who: string; called: number; right: number }[]
  died: { ref: string; times: number; how: Record<string, number> }[]
  watched: boolean
  team: { looking: string[]; signoffs: number; questions: number; rooms: number } | null
  again: number
}

declare module 'claude-code' {
  interface PluginState {
    sniffdog: { pulse: Shaped<Pulse | null>; told: Shaped<string[]> }
  }
}

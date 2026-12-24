import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Pulse, Race, Reading } from '../types'

// The pane beside the chat: a fix's test as a race between two copies, drawn as it runs, and what else is open.
// Everything it shows comes from `sniffdog-guard pulse`, which reads this machine's files and never the network.

const PANE = 'live'
const COMMAND = 'sniffdog-live'
const pulse = atom({ plugin: 'sniffdog', key: 'pulse' } as const, null, { shape: 'pulse-1' })
const told = atom({ plugin: 'sniffdog', key: 'told' } as const, [], { shape: 'told-1' })

const BLOCKS = ' ▁▂▃▄▅▆▇█'
const UNIT: Record<string, string> = { error_rate: '%', memory_usage: '%', p99_latency: ' ms' }

export const short = (ref: string) => ref.split('/').pop() ?? ref

export const amount = (value: number, metric: string) =>
  `${value >= 100 ? Math.round(value) : Number(value.toPrecision(2))}${UNIT[metric] ?? ''}`

/** One line of the race as an area chart, `rows` high, newest reading at the right edge. Both copies share `top`. */
export const chart = (values: readonly number[], width: number, rows: number, top: number): string[] => {
  const size = Math.max(1, values.length / width)
  const columns: number[] = []
  for (let i = 0; i < Math.min(width, values.length); i += 1) {
    const part = values.slice(Math.floor(i * size), Math.max(Math.floor(i * size) + 1, Math.floor((i + 1) * size)))
    columns.push(part.reduce((sum, one) => sum + one, 0) / part.length)
  }

  return Array.from({ length: rows }, (_, row) =>
    columns
      .map(value => {
        const eighths = top > 0 ? Math.round((value / top) * rows * 8) : 0
        const here = Math.max(0, Math.min(8, eighths - (rows - 1 - row) * 8))
        // the lowest row always shows something: a flat zero is a reading too
        return BLOCKS[row === rows - 1 ? Math.max(1, here) : here] ?? ' '
      })
      .join('')
      .padStart(width),
  )
}

export const statusLine = (now: Pulse): string | undefined => {
  const race = now.race
  const last = race?.points[race.points.length - 1]
  if (race && !race.verdict && !race.ended) {
    return last
      ? `${short(race.workload)}: ${amount(last.fix, race.metric)} with the fix, ${amount(last.same, race.metric)} without`
      : `${short(race.workload)}: the test is warming up`
  }
  const parts: string[] = []
  if (now.waiting.length) parts.push(`${now.waiting.length === 1 ? 'a fix waits' : `${now.waiting.length} fixes wait`} for you`)
  const timer = now.timers[0]
  if (timer) parts.push(`${timer.where} goes back in ${Math.max(1, Math.round(timer.left / 60))} min`)

  return parts.length ? parts.join(', ') : undefined
}

async function announce($: EngineInterface, now: Pulse): Promise<void> {
  const race = now.race
  if (!race) return
  const done = Boolean(race.verdict)
  const key = `${race.id}:${done ? 'verdict' : 'start'}`
  const before = await read($, told)
  if (before.includes(key)) return
  await update($, told, list => [...list, key].slice(-60))
  const whose = race.by ? `@${race.by}'s fix for ` : ''
  if (!done && !race.ended) {
    void $.ui.open({ id: PANE, title: 'Sniffdog live' })
    $.ui.toast(`The test of ${whose}${short(race.workload)} is running. Call it before the readings do: /${COMMAND}`)
  }
  if (done && before.includes(`${race.id}:start`)) {
    const line = race.verdict?.sentence ?? race.verdict?.words ?? 'the test is over'
    $.ui.toast(line, { timeoutMs: 12_000 })
    // a test takes minutes: whoever went for a coffee is called back
    await $.ui.notify(line, { title: `${whose}${short(race.workload)}`, key: race.id }).catch(() => null)
  }
}

let misses = 0

/** Ask for the state, show what is new, and come back when the answer says so. */
async function look($: EngineInterface, again = true): Promise<void> {
  const ran = await $.process.run(['sniffdog-guard', 'pulse'], { timeoutMs: 10_000 }).catch(() => null)
  let now: Pulse | null = null
  try {
    now = ran && ran.exitCode === 0 ? (JSON.parse(ran.stdout) as Pulse) : null
  } catch {
    now = null
  }
  misses = now ? 0 : misses + 1
  if (now) {
    const fresh = now
    await update($, pulse, () => fresh)
    $.ui.status(statusLine(fresh))
    await announce($, fresh)
  }
  // not installed, or a Sniffdog from before the pane: stop asking, the rest of the plugin works without it
  if (again && misses < 3) $.clock.after((now?.again ?? 30) * 1000, () => look($))
}

async function answer($: EngineInterface, args: string[]): Promise<void> {
  const ran = await $.process.run(['sniffdog-guard', ...args], { timeoutMs: 20_000 }).catch(() => null)
  if (!ran || ran.exitCode !== 0) {
    $.ui.toast(args[0] === 'call' ? 'Calls are closed: the readings are already in.' : 'There is nothing to hear yet.')
  } else if (args[0] === 'hear') {
    $.ui.toast('Left ear: without the fix. Right ear: with it.')
  }
  await look($, false)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: COMMAND, description: "Watch a fix's test beside the chat, and what else is open" })
    if (e.isInteractive) void look($) // with nobody watching there is nothing to draw

    return next(e)
  })

  on('command.run', { command: COMMAND }, async $ => {
    await look($, false)
    await $.ui.open({ id: PANE, title: 'Sniffdog live' })

    return { text: 'The live pane is open.' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Button, Text } = $.ui.resolve(e)
    const now = await read($, pulse)
    if (!now) {
      return (
        <Box flexDirection="column">
          <Text>Nothing to show yet.</Text>
          <Text dimColor>This fills in once Sniffdog is installed here: /sniffdog:setup</Text>
        </Box>
      )
    }
    const width = Math.max(16, Math.min(90, e.props.bodyColumns - 2))

    const lane = (race: Race, side: 'fix' | 'same', top: number) => {
      const last = race.points[race.points.length - 1] as Reading
      const rows = chart(race.points.map(one => one[side]), width, 3, top)

      return (
        <Box flexDirection="column">
          <Text bold={side === 'fix'}>
            {side === 'fix' ? 'With the fix' : 'Without it'} {amount(last[side], race.metric)}
          </Text>
          {rows.map(row => (
            <Text color={side === 'fix' ? 'success' : undefined} dimColor={side === 'same'} wrap="clip">
              {row}
            </Text>
          ))}
        </Box>
      )
    }

    const draw = (race: Race) => {
      const top = Math.max(1e-9, ...race.points.map(one => Math.max(one.fix, one.same)))
      const good = race.verdict?.outcome === 'confirmed'
      const bad = race.verdict?.outcome === 'aborted' || race.verdict?.outcome === 'refuted'

      return (
        <Box flexDirection="column" gap={1}>
          <Box flexDirection="column">
            <Text bold>
              {race.workload}
              {race.by ? `, run by @${race.by}` : ''}
            </Text>
            {race.what ? <Text dimColor>{race.what}</Text> : null}
            <Text dimColor>
              {race.metric.replace(/_/g, ' ')}, lower is {race.wants === 'up' ? 'worse' : 'better'}. Same live traffic, with the fix and without.
            </Text>
          </Box>
          {race.points.length > 0 ? lane(race, 'same', top) : null}
          {race.points.length > 0 ? lane(race, 'fix', top) : null}
          {race.points.length === 0 && !race.verdict ? (
            <Text>{race.phase === 'running' ? 'The copies are up. Warming up for half a minute.' : 'The copies are starting.'}</Text>
          ) : null}
          {race.verdict ? (
            <Text bold color={good ? 'success' : bad ? 'error' : 'warning'}>
              {race.verdict.sentence ?? race.verdict.words ?? race.verdict.outcome}
            </Text>
          ) : race.points.length > 0 ? (
            <Text dimColor>{race.readings} readings. No verdict yet: this is the race, not the result.</Text>
          ) : null}
          {race.open && !race.called ? (
            <Box gap={1} flexWrap="wrap">
              <Text>Will it work?</Text>
              <Button key="works" label="It will" hotkey="w" onPress={() => answer($, ['call', race.id, 'works'])} />
              <Button key="fails" label="It won't" hotkey="n" onPress={() => answer($, ['call', race.id, 'fails'])} />
            </Box>
          ) : null}
          {race.calls.length > 0 && race.how_it_went.length === 0 ? (
            <Box flexDirection="column">
              {race.calls.map(call => (
                <Text dimColor>
                  {call.who === 'you' ? 'You' : call.who} {call.works === null ? 'made a call. Make yours to see it' : call.works ? 'said it will work' : "said it won't"}
                </Text>
              ))}
            </Box>
          ) : null}
          {race.how_it_went.map(line => (
            <Text>{line}</Text>
          ))}
          {race.points.length >= 4 ? <Button key="hear" label="Listen" hotkey="l" dimColor onPress={() => answer($, ['hear', race.id])} /> : null}
        </Box>
      )
    }

    const quiet = !now.race && !now.waiting.length && !now.timers.length && !now.died.length

    return (
      <Box flexDirection="column" gap={1}>
        {now.race ? draw(now.race) : null}
        {now.waiting.length > 0 ? (
          <Box flexDirection="column">
            <Text bold>Waiting for you</Text>
            {now.waiting.map(one => (
              <Text>
                {one.where}: {one.what}
              </Text>
            ))}
          </Box>
        ) : null}
        {now.timers.length > 0 ? (
          <Box flexDirection="column">
            <Text bold>Goes back by itself</Text>
            {now.timers.map(one => (
              <Text>
                {one.where} in {Math.max(1, Math.round(one.left / 60))} min <Text dimColor>{one.what}</Text>
              </Text>
            ))}
          </Box>
        ) : null}
        {now.died.length > 0 ? (
          <Box flexDirection="column">
            <Text bold>Went down in the last hour</Text>
            {now.died.map(one => (
              <Text>
                {one.ref} {one.times === 1 ? 'once' : `${one.times} times`} <Text dimColor>{Object.keys(one.how).join(', ')}</Text>
              </Text>
            ))}
          </Box>
        ) : null}
        {quiet ? (
          <Text dimColor>{now.watched ? 'Nothing has gone down in the last hour.' : 'Nothing is running. `sniffdog brief --live` would also show what goes down.'}</Text>
        ) : null}
        {now.team && now.team.looking.length > 0 ? <Text dimColor>Here too: {now.team.looking.join(', ')}</Text> : null}
        {now.standings.length > 1 ? (
          <Box flexDirection="column">
            <Text bold>Who calls it best</Text>
            {now.standings.map(one => (
              <Text>
                {one.who === 'you' ? 'You' : one.who} {one.right} of {one.called}
              </Text>
            ))}
          </Box>
        ) : null}
      </Box>
    )
  })
}

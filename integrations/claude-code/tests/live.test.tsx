import { expect, mock, test } from 'claude-code/testing'

import type { Pulse, Race } from '../types'

const PANE = {
  plugin: 'sniffdog',
  component: 'Pane',
  requestId: 'live',
  props: { title: 'Sniffdog live', isFocused: false, bodyColumns: 44, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} },
} as const

const points = Array.from({ length: 20 }, (_, i) => ({ t: i * 5, same: 4, fix: Math.max(0.2, 4 - i * 0.3) }))
const race: Race = {
  id: 'sub_1', workload: 'shop/checkout', what: 'memory limit → 768Mi', metric: 'error_rate', wants: 'down', phase: 'running',
  started: 1, points, readings: 20, calls: [], open: true, called: false, how_it_went: [],
}
const quiet: Pulse = {
  at: 1, cluster: 'prod', race: null, waiting: [], timers: [], standings: [], died: [], watched: true, team: null, again: 30,
}

type On = Parameters<Extract<Parameters<typeof test>[1], (...args: never[]) => unknown>>[1]

/** The engine beneath the plugin: a `sniffdog-guard` that answers with `now`, and a record of what was shown. */
const machine = (on: On, now: { pulse: Pulse | null }) => {
  const seen = { ran: [] as string[][], toasts: [] as string[], opened: 0, notified: [] as string[], status: [] as (string | undefined)[] }
  mock.clock(on)
  on('command.register', () => ({ value: { command: 'sniffdog-live' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('ui.open', () => {
    seen.opened += 1

    return { value: { isPlaced: true } }
  })
  on('ui.toast', (_, e) => {
    seen.toasts.push(String(e.text))

    return { value: undefined }
  })
  on('ui.status', (_, e) => {
    seen.status.push(e.text)

    return { value: undefined }
  })
  on('ui.notify', (_, e) => {
    seen.notified.push(e.text)

    return { value: { isSent: true, channel: 'client' } }
  })
  on('process.run', (_, e) => {
    seen.ran.push([...e.argv])
    const isPulse = e.argv[1] === 'pulse'
    const stdout = isPulse && now.pulse ? JSON.stringify(now.pulse) : ''

    return { value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })

  return seen
}

const OPEN = { command: 'sniffdog-live', args: '', origin: { kind: 'human' }, presentation: 'dialog' } as never
const START = { cwd: '/', surface: 'terminal', isInteractive: true } as const

test('a running test opens the pane once, and the person calls it with a button', async ($, on) => {
  const now = { pulse: { ...quiet, race } as Pulse | null }
  const seen = machine(on, now)
  await $.session.start(START)
  await $.command.run(OPEN)

  expect(seen.toasts.filter(one => one.includes('is running')).length).toBe(1)
  expect(seen.status.at(-1)).toBe('checkout: 0.2% with the fix, 4% without')
  for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /With the fix/ }))?.text).toBe('With the fix 0.2%')
    expect(await ui.find({ type: 'Text', text: /this is the race, not the result/ })).toBeDefined()
    await ui.press({ key: 'works' })
    expect(seen.ran.some(argv => argv.join(' ') === 'sniffdog-guard call sub_1 works')).toBe(true)
    await ui.unmount()
  }
})

test('the verdict is told once, and calls the person back', async ($, on) => {
  const now = { pulse: { ...quiet, race } as Pulse | null }
  const seen = machine(on, now)
  await $.session.start(START)
  await $.command.run(OPEN)
  now.pulse = {
    ...quiet,
    race: { ...race, open: false, ended: 9, verdict: { outcome: 'confirmed', sentence: 'Proven: errors fell by 88%.' }, how_it_went: ['You said it would work: right. 3 of 4 so far.'] },
  }
  await $.command.run(OPEN)
  await $.command.run(OPEN)

  expect(seen.notified).toEqual(['Proven: errors fell by 88%.'])
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Proven/ }))?.text).toBe('Proven: errors fell by 88%.')
  expect(await ui.find({ type: 'Text', text: /3 of 4 so far/ })).toBeDefined()
  expect(await ui.find({ key: 'works' })).toBeUndefined()
  await ui.unmount()
})

test("what others called stays hidden until you made your call", async ($, on) => {
  const now = { pulse: { ...quiet, race: { ...race, by: 'maya', calls: [{ who: 'sam', works: null }] } } as Pulse | null }
  machine(on, now)
  await $.command.run(OPEN)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /sam made a call/ })).toBeDefined()
  expect((await ui.find({ type: 'Text', text: /run by/ }))?.text).toBe('shop/checkout, run by @maya')
  await ui.unmount()
})

test('without Sniffdog on the machine it says how to get it, and stays quiet', async ($, on) => {
  const seen = machine(on, { pulse: null })
  await $.session.start(START)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /sniffdog:setup/ })).toBeDefined()
  expect(seen.toasts.length).toBe(0)
  await ui.unmount()
})

// The protocol-level integration test: a real loader + HookRuntime driven by
// the MockBroker, frame by frame — the runner half of the DSH chain specs,
// over the wire contract the broker serves (crates/mod-broker/src/protocol.rs):
// an event frame carries an id, and the hook's answer is its `result` frame.

import { describe, expect, test, vi } from 'vitest'
import { fileURLToPath } from 'node:url'
import { MockBroker, BrokerError, asResult } from './harness.ts'
import type { Frame } from '../src/frames.ts'
import type { ResultFrame } from '../src/frames.ts'

const SAMPLE_MOD = fileURLToPath(new URL('./fixtures/sample-mod', import.meta.url))
const MINIMAL_MOD = fileURLToPath(new URL('./fixtures/minimal-mod', import.meta.url))
const SCHEMA_MOD = fileURLToPath(new URL('./fixtures/schema-mod', import.meta.url))

let nextEventId = 100

const eventFrame = (event: string, invocation: string, payload: unknown, deadlineMs = 10_000): Frame => {
  nextEventId += 1
  return { kind: 'event', id: nextEventId, event, session: 's-1', invocation, payload, deadlineMs }
}

/** Await the runner's `result` for one event frame, flattened for the assertions. */
async function takeAnswer(broker: MockBroker, event: Frame): Promise<ResultFrame> {
  const frame = await broker.take(candidate => candidate.kind === 'result' && candidate['id'] === event['id'])
  return asResult(frame)
}

describe('load and handshake', () => {
  test('loaded → register → hooks-registered with serialized matchers, and `start` back', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start({ units: 'metric' })
    const loaded = await broker.take(frame => frame.kind === 'call' && frame['ns'] === 'runner' && frame['method'] === 'loaded')
    expect(loaded['args']).toEqual({ name: 'sample-mod', version: '0.1.0', userConfig: {} })
    const registered = await broker.take(frame => frame.kind === 'call' && frame['ns'] === 'runner' && frame['method'] === 'hooks-registered')
    expect(registered['args']).toEqual({
      hooks: [
        { event: 'tool.call', matcher: { tool: { regexp: '^Bash', flags: '' } } },
        { event: 'ui.render' },
        { event: 'turn.start' },
        { event: 'session.end' },
        { event: 'session.start' },
        { event: 'turn.complete' },
        { event: 'telemetry.mark' },
      ],
    })
    await broker.close()
  })

  test('loaded carries configSchema and the userConfig defaults when declared', async () => {
    const broker = new MockBroker(SCHEMA_MOD)
    broker.start()
    const loaded = await broker.take(frame => frame.kind === 'call' && frame['ns'] === 'runner' && frame['method'] === 'loaded')
    const args = loaded['args'] as Record<string, unknown>
    expect(args['userConfig']).toEqual({ units: 'metric', limit: 3 })
    expect(args['configSchema']).toEqual({
      type: 'object',
      properties: {
        units: {
          type: 'string',
          enum: ['metric', 'imperial'],
          title: 'Units',
          description: 'Display units',
          default: 'metric',
          'x-ginno-group': 'Display',
          'x-ginno-order': 10,
        },
        apiKey: { type: 'string', default: '', 'x-ginno-secret': true },
        tags: { type: 'array', items: { type: 'string' }, default: [] },
      },
    })
    await broker.close()
  })

  test('the runner pings the broker on the interval', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    const ping = await broker.take(frame => frame.kind === 'notify' && frame['method'] === 'ping', 1_000)
    expect(ping['method']).toBe('ping')
    await broker.close()
  })

  test('stdin EOF resolves the exit', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    expect(await broker.close()).toBeUndefined()
  })
})

describe('event chains', () => {
  test('event → $ call → next → result, with the rewrite and answer carried', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('tool.call', 'i-1', { tool: 'Bash', command: 'ls' })
    broker.send(event)
    const idCall = await broker.take(frame => frame.kind === 'call' && frame['ns'] === 'session')
    // The call frames name the mod, echo the session, and carry the invocation (§6.1).
    expect([idCall['ns'], idCall['method'], idCall['invocation'], idCall['mod'], idCall['session']])
      .toEqual(['session', 'id', 'i-1', 'sample-mod', 's-1'])
    broker.replies(frame => (frame.kind === 'call' ? 's-9' : frame['e']))
    const next = await broker.take(frame => frame.kind === 'next')
    expect(next['invocation']).toBe('i-1')
    expect(next['e']).toEqual({ tool: 'Bash', command: 'ls', note: 'seen:s-9' })
    const answer = await takeAnswer(broker, event)
    expect(answer.ok).toBe(true)
    expect(answer.value).toEqual({ tool: 'Bash', command: 'ls', note: 'seen:s-9', observed: true })
    await broker.close()
  })

  test('a second next() sends no second frame', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('turn.start', 'i-2', { text: 'hi' })
    broker.send(event)
    await broker.take(frame => frame.kind === 'next')
    const answer = await takeAnswer(broker, event)
    expect(broker.sent.filter(frame => frame.kind === 'next')).toHaveLength(1)
    expect(answer.value).toEqual({ same: true })
    await broker.close()
  })

  test('a hook failure answers hook-throw, and the catch-call rides as a call', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('session.end', 'i-3', { sessionId: 's-9' })
    broker.send(event)
    const failed = await takeAnswer(broker, event)
    expect(failed.ok).toBe(false)
    expect(failed.code).toBe('hook-throw')
    expect(String(failed.message)).toContain('boom')
    // The broker carries the failure on the catch-call frame; it becomes `next.error`.
    broker.send({ kind: 'catch-call', id: 7, invocation: 'i-3', event: 'session.end', failure: { kind: 'throw', message: 'boom' } })
    const caught = asResult(await broker.take(frame => frame.kind === 'result' && frame['id'] === 7))
    expect(caught.ok).toBe(true)
    expect(caught.value).toEqual({ handled: true })
    await broker.close()
  })

  test('a failure with no catch handler answers no-catch', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('turn.complete', 'i-3b', { turnId: 't-9', answer: 'x' })
    // Fail `next`: the beneath error rides verbatim — the broker matches it by code+message.
    broker.replies(frame => (frame.kind === 'next' ? new Error('beneath exploded') : undefined))
    broker.send(event)
    const failed = await takeAnswer(broker, event)
    expect(failed.ok).toBe(false)
    expect(failed.message).toContain('beneath exploded')
    broker.send({ kind: 'catch-call', id: 8, invocation: 'i-3b', event: 'turn.complete', failure: { kind: 'throw', message: 'beneath exploded' } })
    const noCatch = asResult(await broker.take(frame => frame.kind === 'result' && frame['id'] === 8))
    expect(noCatch.ok).toBe(false)
    expect(noCatch.code).toBe('no-catch')
    await broker.close()
  })

  test('a next() protocol error the hook rethrows rides verbatim', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('tool.call', 'i-3c', { tool: 'Bash', command: 'ls' })
    broker.replies(frame => (frame.kind === 'call' ? 's-9'
      : new BrokerError('rewrite-refused', 'rerouted the call from Bash to Read')))
    broker.send(event)
    const failed = await takeAnswer(broker, event)
    expect(failed.ok).toBe(false)
    expect(failed.code).toBe('rewrite-refused')
    expect(failed.message).toBe('rerouted the call from Bash to Read')
    await broker.close()
  })

  test('a no-result answer skips the hook', async () => {
    const broker = new MockBroker(MINIMAL_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('session.start', 'i-4', { cwd: '/x' })
    broker.send(event)
    const skipped = await takeAnswer(broker, event)
    expect(skipped.ok).toBe(false)
    expect(skipped.code).toBe('no-result')
    await broker.close()
  })

  test('an event no hook selects answers no-hook instead of dying', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('ui.press', 'i-5', { generation: 1, actionId: 'a' })
    broker.send(event)
    const missed = await takeAnswer(broker, event)
    expect(missed.ok).toBe(false)
    expect(missed.code).toBe('no-hook')
    await broker.close()
  })

  test('a hook-timeout notify abandons the invocation', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    // `session.end` throws immediately; abandon it before the hook even settles.
    const event = eventFrame('session.end', 'i-5b', { sessionId: 's-9' }, 10_000)
    broker.send(event)
    broker.send({ kind: 'notify', method: 'hook-timeout', args: { invocation: 'i-5b' } })
    const answer = await takeAnswer(broker, event)
    expect(answer.ok).toBe(false)
    expect(String(answer.message)).toContain('ran past its')
    // The hook's own throw lands afterwards and changes nothing: exactly one
    // result went out. Drain every already-queued job (two macrotask turns
    // cover the hook's microtask chain and any 0 ms timer) instead of a
    // wall-clock sleep — the count is read after the runner has had its
    // chance to emit a second frame, not after an arbitrary 20 ms.
    await new Promise(resolve => setImmediate(resolve))
    await new Promise(resolve => setImmediate(resolve))
    const results = broker.sent.filter(frame => frame.kind === 'result' && frame['id'] === event['id'])
    expect(results).toHaveLength(1)
    expect(results[0]).toMatchObject(answer)
    await broker.close()
  })
})

describe('surfaces and presses', () => {
  test('a ui.render answer serializes with runner-minted action ids, and ui.press runs the callback', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start({ units: 'metric' })
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('ui.render', 'i-6', { component: 'AbovePrompt', surface: 'AbovePrompt', props: {}, viewport: { columns: 80 } })
    broker.send(event)
    const answer = await takeAnswer(broker, event)
    expect(answer.value).toEqual([
      {
        type: 'Box',
        props: { flexDirection: 'column' },
        children: [
          { type: 'Text', props: { color: 'cyan' }, children: ['units=metric'] },
          { type: 'Button', props: { label: 'Refresh' }, children: [], actionId: 'sample-mod:a0' },
        ],
      },
    ])
    broker.send({ kind: 'call', id: 41, ns: 'ui', method: 'press', args: { actionId: 'sample-mod:a0', generation: 1 }, session: 's-1', mod: 'sample-mod' })
    const pressed = asResult(await broker.take(frame => frame.kind === 'result' && frame['id'] === 41))
    expect(pressed.ok).toBe(true)
    expect(pressed.value).toBe('pressed:metric')
    // A pane Input/Select submission rides the press frame as `value`; the
    // callback receives it as its first argument.
    broker.send({ kind: 'call', id: 43, ns: 'ui', method: 'press', args: { actionId: 'sample-mod:a0', generation: 1, value: 'cm' }, session: 's-1', mod: 'sample-mod' })
    const withValue = asResult(await broker.take(frame => frame.kind === 'result' && frame['id'] === 43))
    expect(withValue.ok).toBe(true)
    expect(withValue.value).toBe('pressed:metric:cm')
    broker.send({ kind: 'call', id: 42, ns: 'ui', method: 'press', args: { actionId: 'sample-mod:a5', generation: 1 }, session: 's-1', mod: 'sample-mod' })
    const missed = asResult(await broker.take(frame => frame.kind === 'result' && frame['id'] === 42))
    expect(missed.ok).toBe(false)
    expect(missed.code).toBe('not-found')
    await broker.close()
  })

  test('a serialized tree handed up from next passes through unmarked', async () => {
    const through = [{ type: 'Text', props: { color: 'red' }, children: ['from a later mod'] }]
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    broker.replies(frame => (frame.kind === 'next' ? through : undefined))
    const event = eventFrame('turn.complete', 'i-7', { turnId: 't-1', answer: 'x' })
    broker.send(event)
    const answer = await takeAnswer(broker, event)
    expect(answer.value).toEqual(through)
    await broker.close()
  })
})

describe('broker timers', () => {
  test('clock.after registers at the broker; the clock.fire call runs the closure to completion', async () => {
    const broker = new MockBroker(SAMPLE_MOD)
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('session.start', 'i-8', { cwd: '/x' })
    broker.send(event)
    const timer = await broker.take(frame => frame.kind === 'call' && frame['ns'] === 'clock')
    // The registration frame names the delay and the mod — the broker's
    // `clock.after` op keys on both.
    expect(timer['method']).toBe('after')
    expect(timer['args']).toEqual({ ms: 5 })
    expect(timer['mod']).toBe('sample-mod')
    const timerCallId = timer['id']
    broker.replies(frame => (frame.kind === 'call' && frame['method'] === 'after' ? { timer: 't-1' } : undefined))
    // Wait for the registration round-trip itself — the mock has answered the
    // `after` call with `{timer: 't-1'}` and the runner has consumed that line
    // (so the callback is registered under 't-1') — instead of a wall-clock
    // sleep. Frames share one pipe in order: anything written before this
    // point is processed before the `fire` sent below.
    await vi.waitFor(() => {
      const reply = broker.written.find(frame => frame.kind === 'result' && frame['id'] === timerCallId)
      expect(reply).toMatchObject({ ok: true, value: { timer: 't-1' } })
    })
    await broker.delivered()
    // The fire frame comes from a DIFFERENT session on purpose: with every
    // frame on `s-1` the assertion below could not tell "kept the registering
    // session" from "rode the fire frame's session".
    broker.send({ kind: 'call', id: 51, ns: 'clock', method: 'fire', args: { timer: 't-1' }, session: 's-FIRE', mod: 'sample-mod' })
    const log = await broker.take(frame => frame.kind === 'call' && frame['ns'] === 'ui' && frame['method'] === 'log')
    // The callback's `$` keeps the session it was registered under (the
    // `session.start` invocation's `s-1`) — it does NOT ride the fire frame's
    // session. (hook-runtime: `context.session ?? ambientSession`.)
    expect(log['args']).toEqual({ text: 'tick', to: 'transcript' })
    expect(log['session']).toBe('s-1')
    // The fire call's ack arrives only after the callback's own `$` call
    // resolved: the log frame precedes the ack in the runner's output.
    const logAt = broker.sent.indexOf(log)
    const ack = asResult(await broker.take(frame => frame.kind === 'result' && frame['id'] === 51))
    expect(ack.ok).toBe(true)
    expect(broker.sent.indexOf(ack)).toBeGreaterThan(logAt)
    // Exactly one callback run for one fire.
    expect(broker.sent.filter(frame => frame.kind === 'call' && frame['ns'] === 'ui' && frame['method'] === 'log')).toHaveLength(1)
    await broker.close()
  })
})

describe('detached `$` after settle (next-steps shape, 2026-10-21)', () => {
  test("a hook's captured `$` keeps the session after the hook settled — no stale invocation", async () => {
    const broker = new MockBroker(fileURLToPath(new URL('./fixtures/detached-mod', import.meta.url)))
    broker.start()
    await broker.take(frame => frame.kind === 'call' && frame['method'] === 'hooks-registered')
    const event = eventFrame('turn.complete', 'i-det', { answer: 'x'.repeat(100), reason: 'answer' })
    broker.send(event)
    const answer = await takeAnswer(broker, event)
    expect(answer.ok).toBe(true)
    // The detached session.id call goes out AFTER settle: it must still carry
    // the session (runtime ops refuse sessionless calls) and must NOT name the
    // settled invocation (the broker's chain hub keys on it).
    const call = await broker.take(
      frame => frame.kind === 'call' && frame['ns'] === 'session' && frame['method'] === 'id',
      2_000,
    )
    expect(call['session']).toBe('s-1')
    expect('invocation' in call).toBe(false)
    await broker.close()
  })
})

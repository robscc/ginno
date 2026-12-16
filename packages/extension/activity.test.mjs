import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {createContext, runInContext} from 'node:vm';

const source = readFileSync(new URL('./src/background.js', import.meta.url), 'utf8')
  .replace(/\nconnectRelay\(\);\s*$/, '\n');

function worker() {
  const events = {};
  const event = key => ({addListener(fn) { events[key] = fn; }});
  const sent = [];
  const tab = {id: 7, windowId: 12, active: true};
  const chrome = {
    storage: {local: {get: async () => ({})}},
    debugger: {onEvent: event('debug'), onDetach: event('detach')},
    runtime: {onMessage: event('message'), onInstalled: event('install'), onStartup: event('start')},
    windows: {onFocusChanged: event('focus')},
    tabs: {onActivated: event('activate'), onRemoved: event('remove'), onAttached: event('move'),
      onUpdated: event('update'), get: async () => tab},
    scripting: {executeScript: async () => {}},
  };
  const context = createContext({chrome, tab, sent, JSON, console, setTimeout() {}, clearTimeout() {}});
  const run = code => runInContext(code, context);
  run(source);
  run('transport = {send: frame => sent.push(JSON.parse(frame))}');
  return {chrome, run, events, sent, tab};
}

test('only observed tab transitions, no titles/keys, no stale transport', async () => {
  const {run, events, sent} = worker();
  await run('watchTab(tab, transport)');
  events.activate({tabId: 23, windowId: 99});
  events.activate({tabId: 23, windowId: 12});
  events.activate({tabId: 23, windowId: 12});
  events.focus(-1);
  events.focus(12);
  events.activate({tabId: 7, windowId: 12});
  events.move(7, {newWindowId: 5});
  run('transport = {send: frame => sent.push(JSON.parse(frame))}');
  events.focus(-1);
  assert.deepEqual(sent.map(f => f.params.kind), ['watch','hidden','blur','focus','visible','moved']);
  for (const {method,params} of sent) {
    assert.equal(method, 'browserActivity');
    assert.deepEqual(params, {tabId:7, windowId:params.kind === 'moved' ? 5 : 12, kind:params.kind});
  }
});

test('isolated listener forwards no input content, discounts one matching CDP echo', async () => {
  const {chrome, run, events, sent, tab} = worker();
  await run('watchTab(tab, transport)');
  const sender = {tab, frameId: 0};
  const signal = {type:'GINNO_ACTIVITY', kind:'keyboard', token:1};
  events.message({...signal, token:2}, sender);
  events.message(signal, {...sender, frameId:2});
  chrome.debugger.sendCommand = async () => {
    events.message(signal, sender);
    events.message(signal, sender);
  };
  await run('cdp(7, "Input.dispatchKeyEvent", {type:"keyDown"})');
  assert.deepEqual(sent.map(f => f.params.kind), ['watch','keyboard']);
  run(`globalThis.AbortController = class {abort(){}};
       globalThis.window = {addEventListener(type, fn){this[type] = fn}};
       installActivity(1)`);
  chrome.runtime.sendMessage = async msg => events.message(msg, sender);
  run(`window.keydown({isTrusted:false});
       window.pointerdown({isTrusted:true, get key(){throw Error('read key')},get target(){throw Error('read target')}})`);
  assert.deepEqual(sent.at(-1).params, {tabId:7,windowId:12,kind:'pointer'});
});

test('background creation and interrupted queue never activate or replay input', async () => {
  const {chrome, run, events, sent, tab} = worker();
  chrome.tabs.create = async args => {
    assert.equal(args.active, false);
    return {...tab, active:args.active};
  };
  run('activeCommand = {source:transport, params:{}}; groupTab = async () => {};');
  await run('tabsCreate({})');
  run('enqueue(4, {tool:"browser_computer", arguments:{tabId:7,action:"left_click"}}, transport)');
  events.activate({tabId:7, windowId:12});
  await run('activeCommand = null; processQueue()');
  assert.equal(sent.at(-1).error.code, 'USER_ACTIVE');
  let attempts = 0;
  chrome.debugger.sendCommand = async () => { attempts++; throw Error('lost'); };
  await assert.rejects(run('computer(7, {action:"scroll"})'), /lost/);
  assert.equal(attempts, 1);
});

test('handoff only interrupts the targeted tab, Stop reports takeover', async () => {
  const {run, sent, events, tab} = worker();
  await run('watchTab(tab, transport)');
  run(`activeCommand = {source:transport,params:{arguments:{tabId:8}}};
       enqueue(1,{arguments:{tabId:7}},transport);
       onFrame(JSON.stringify({method:'browserHandoff',params:{tabId:7}}),transport)`);
  assert.equal(run('queue[0].interrupted'), true);
  assert.equal(run('S.stopRequested'), false);
  events.message({type:'GINNO_STOP_TOOL'}, {tab}, () => {});
  assert.equal(sent.at(-2).params.kind,'takeover');
  assert.equal(sent.at(-1).method,'stopToolExecution');
});

test('takeover while typing releases the held key without sending char or next key', async () => {
  const {run, chrome} = worker();
  run('activeCommand = {source:transport,params:{arguments:{tabId:7}}}');
  const calls = [];
  chrome.debugger.sendCommand = async (_, method, params) => {
    calls.push(params.type);
    if (calls.length === 1) run('interruptTab(7)');
  };
  await assert.rejects(run('computer(7, {action:"type",text:"xy"})'), /USER_ACTIVE/);
  assert.deepEqual(calls, ['keyDown','keyUp']);
});

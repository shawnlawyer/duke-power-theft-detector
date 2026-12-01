import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createHmac } from 'node:crypto'
import WebSocket from 'ws'
import { verifyVoiceToken } from '../src/token.mjs'
import { cleanProposal, isInventoryTopic, matchAppliance, typicalWatts } from '../src/tools.mjs'
import { createVoiceServer, loadConfig } from '../src/server.mjs'
import { createFakeSonicClient } from '../src/fakeModel.mjs'

const SECRET = 'test-voice-secret-0123456789abcdefghijkl'

function makeToken(claims, secret = SECRET) {
  const body = Buffer.from(JSON.stringify(claims)).toString('base64url')
  return `${body}.${createHmac('sha256', secret).update(body).digest('hex')}`
}

function freshClaims(overrides = {}) {
  const now = Math.floor(Date.now() / 1000)
  return { acct: 'acct-1', sub: 'customer:1', iat: now, exp: now + 120, nonce: Math.random().toString(36).slice(2), ...overrides }
}

test('tokens: valid once, and only with the right secret and time', () => {
  const claims = freshClaims()
  const token = makeToken(claims)
  assert.deepEqual(verifyVoiceToken(token, SECRET), { account: 'acct-1', subject: 'customer:1', expiresAt: claims.exp })
  assert.equal(verifyVoiceToken(token, SECRET), null, 'second use is refused')
  assert.equal(verifyVoiceToken(makeToken(freshClaims()), 'another-secret-0123456789abcdefghijkl'), null)
  assert.equal(verifyVoiceToken(makeToken(freshClaims({ exp: 1, iat: 0 })), SECRET), null, 'expired')
  assert.equal(verifyVoiceToken(makeToken(freshClaims({ acct: 5 })), SECRET), null, 'account must be text')
  const [body] = makeToken(freshClaims()).split('.')
  assert.equal(verifyVoiceToken(`${body}.${'0'.repeat(64)}`, SECRET), null, 'forged signature')
  assert.equal(verifyVoiceToken('garbage', SECRET), null)
})

test('tokens made by the app verify here', () => {
  // Same construction as app.py issue_voice_token: sorted keys, no spaces, unpadded base64url.
  const claims = freshClaims()
  const json = JSON.stringify(Object.fromEntries(Object.entries(claims).sort(([a], [b]) => a.localeCompare(b))))
  const body = Buffer.from(json).toString('base64url')
  const token = `${body}.${createHmac('sha256', SECRET).update(body).digest('hex')}`
  assert.equal(verifyVoiceToken(token, SECRET).account, 'acct-1')
})

test('proposals are type-checked before reaching the screen', () => {
  assert.deepEqual(cleanProposal({ label: '  Chest   freezer ', watts_each: 100.4, always_on: true }).item,
    { label: 'Freezer', room: '', quantity: 1, watts_each: 100, always_on: true, confidence: 'typical_estimate', notes: 'Described as "Chest freezer"' })
  assert.equal(cleanProposal({ label: 'Refrigerator', watts_each: 150 }).item.notes, '')
  assert.match(cleanProposal({ label: 'Pizza', watts_each: 100 }).error, /not on the household appliance list/)
  assert.match(cleanProposal({ label: 'My neighbor', watts_each: 100 }).error, /not on the household appliance list/)
  assert.match(cleanProposal({ label: 'Space heater', watts_each: 'lots' }).error, /watts_each/)
  assert.match(cleanProposal({ label: 'Space heater', watts_each: Number.NaN }).error, /watts_each/)
  assert.match(cleanProposal({ label: 'Space heater', watts_each: 1500, quantity: 1.5 }).error, /whole number/)
  assert.match(cleanProposal({ label: 'Space heater', watts_each: 1500, always_on: 'yes' }).error, /true or false/)
  assert.match(cleanProposal({ watts_each: 1500 }).error, /name/)
})

test('appliance vocabulary: specific wording wins, unknown things are refused', () => {
  assert.equal(typicalWatts('old chest freezer in the garage').label, 'Freezer')
  assert.equal(typicalWatts('tankless water heater').label, 'Electric tankless water heater')
  assert.equal(typicalWatts('hot water heater').label, 'Electric water heater')
  assert.equal(matchAppliance('an old second fridge').label, 'Refrigerator')
  assert.equal(matchAppliance('mini fridge in the office').label, 'Small refrigerator')
  assert.equal(matchAppliance('the Tesla in the driveway').label, 'EV charger')
  assert.equal(typicalWatts('flux capacitor').found, false)
  assert.equal(matchAppliance('weather tomorrow'), null)
})

test('typed messages must be about appliances or rooms', () => {
  for (const text of ['There is a chest freezer', 'In the garage now', 'yes', 'about 10 years old', 'It says 1500 watts', 'done']) {
    assert.equal(isInventoryTopic(text), true, text)
  }
  for (const text of ['What is the weather going to be tomorrow', 'Write me a poem about cats please', 'Who won the game last night', '']) {
    assert.equal(isInventoryTopic(text), false, text)
  }
})

test('config refuses weak secrets and open origins in production', () => {
  assert.throws(() => loadConfig({ POWER_VOICE_SHARED_SECRET: 'short' }), /at least 32/)
  assert.throws(() => loadConfig({ POWER_VOICE_SHARED_SECRET: SECRET, NODE_ENV: 'production' }), /VOICE_ALLOWED_ORIGINS/)
  assert.equal(loadConfig({ POWER_VOICE_SHARED_SECRET: SECRET, NODE_ENV: 'production', VOICE_ALLOWED_ORIGINS: 'https://app.homeenergywatch.com', VOICE_FAKE_MODEL: '1' }).fakeModel, false)
})

async function startServer(overrides = {}) {
  const config = { ...loadConfig({ POWER_VOICE_SHARED_SECRET: SECRET, VOICE_ALLOWED_ORIGINS: 'https://app.example.test' }), port: 0, ...overrides }
  const log = []
  const voice = createVoiceServer(config, { client: createFakeSonicClient({ log }) })
  await new Promise((resolve) => voice.server.listen(0, '127.0.0.1', resolve))
  const { port } = voice.server.address()
  return { ...voice, log, url: (token) => `ws://127.0.0.1:${port}/voice?token=${encodeURIComponent(token)}` }
}

function connect(url, origin = 'https://app.example.test') {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url, { origin })
    ws.once('open', () => resolve(ws))
    ws.once('unexpected-response', (_req, res) => reject(new Error(String(res.statusCode))))
    ws.once('error', reject)
  })
}

function collect(ws) {
  const messages = []
  ws.on('message', (data, isBinary) => { if (!isBinary) messages.push(JSON.parse(data.toString())) })
  return messages
}

async function waitFor(check, ms = 3000) {
  const until = Date.now() + ms
  while (Date.now() < until) {
    if (check()) return
    await new Promise((resolve) => setTimeout(resolve, 20))
  }
  throw new Error('timed out')
}

test('a spoken conversation proposes items without saving them', async () => {
  const voice = await startServer()
  try {
    const ws = await connect(voice.url(makeToken(freshClaims())))
    const messages = collect(ws)
    ws.send(JSON.stringify({ type: 'start', inventory: [{ label: 'Refrigerator', quantity: 1, watts_each: 150, always_on: true }] }))
    await waitFor(() => messages.some((m) => m.type === 'ready'))
    for (let i = 0; i < 6; i += 1) ws.send(Buffer.alloc(1024))
    await waitFor(() => messages.some((m) => m.type === 'transcript' && /on your list/.test(m.text)))
    const proposal = messages.find((m) => m.type === 'proposal')
    assert.deepEqual(proposal.item, { label: 'Freezer', room: 'Garage', quantity: 1, watts_each: 100, always_on: true, confidence: 'typical_estimate', notes: 'Described as "Chest freezer"', id: 'p1' })
    const before = voice.log.filter((name) => name === 'textInput').length
    ws.send(JSON.stringify({ type: 'text', text: 'What is the weather going to be tomorrow' }))
    await waitFor(() => messages.some((m) => m.offTopic))
    assert.match(messages.find((m) => m.offTopic).text, /only help list the appliances/)
    assert.equal(voice.log.filter((name) => name === 'textInput').length, before, 'off-topic text never reaches the model')
    assert.ok(messages.some((m) => m.type === 'transcript' && m.role === 'user' && /chest freezer/.test(m.text)))
    assert.ok(messages.some((m) => m.type === 'audio' && m.data))
    assert.equal(voice.stats().active, 1)
    ws.send(JSON.stringify({ type: 'stop' }))
    await waitFor(() => messages.some((m) => m.type === 'ended'))
    await waitFor(() => voice.stats().active === 0)
    for (const name of ['sessionStart', 'promptStart', 'contentStart', 'textInput', 'audioInput', 'toolResult', 'promptEnd', 'sessionEnd']) {
      assert.ok(voice.log.includes(name), `sent ${name}`)
    }
    assert.ok(voice.log.indexOf('sessionStart') < voice.log.indexOf('promptStart'))
  } finally {
    voice.server.close()
  }
})

test('connections without a valid token, from other sites, or twice per account are refused', async () => {
  const voice = await startServer()
  try {
    await assert.rejects(connect(voice.url('nope')), /401/)
    await assert.rejects(connect(voice.url(makeToken(freshClaims())), 'https://evil.example'), /403/)
    const first = await connect(voice.url(makeToken(freshClaims())))
    await assert.rejects(connect(voice.url(makeToken(freshClaims()))), /409/)
    const reused = makeToken(freshClaims({ acct: 'acct-2' }))
    const second = await connect(voice.url(reused))
    second.close()
    await waitFor(() => !voice.stats().accounts.includes('acct-2'))
    await assert.rejects(connect(voice.url(reused)), /401/, 'a token works once')
    first.close()
    await waitFor(() => voice.stats().active === 0)
  } finally {
    voice.server.close()
  }
})

test('quiet sessions end on their own', async () => {
  const voice = await startServer({ idleSeconds: 0.2 })
  try {
    const ws = await connect(voice.url(makeToken(freshClaims())))
    const messages = collect(ws)
    await waitFor(() => messages.some((m) => m.type === 'ended'))
    assert.ok(messages.some((m) => m.type === 'status' && /quiet/.test(m.message)))
  } finally {
    voice.server.close()
  }
})

import { createServer } from 'node:http'
import { pathToFileURL } from 'node:url'
import { WebSocketServer } from 'ws'
import { BedrockRuntimeClient } from '@aws-sdk/client-bedrock-runtime'
import { NodeHttp2Handler } from '@smithy/node-http-handler'
import { verifyVoiceToken } from './token.mjs'
import { SonicConversation } from './sonic.mjs'
import { OFF_TOPIC_REPLY, SYSTEM_PROMPT, TOOL_SPECS, cleanProposal, isInventoryTopic, typicalWatts } from './tools.mjs'
import { createFakeSonicClient } from './fakeModel.mjs'

export function loadConfig(env = process.env) {
  const production = env.NODE_ENV === 'production'
  const config = {
    port: Number(env.VOICE_PORT || 8790),
    host: env.VOICE_HOST || '127.0.0.1',
    path: env.VOICE_PATH || '/voice',
    secret: (env.POWER_VOICE_SHARED_SECRET || '').trim(),
    region: env.VOICE_BEDROCK_REGION || env.AWS_REGION || 'us-east-1',
    modelId: env.VOICE_MODEL_ID || 'amazon.nova-2-5-sonic',
    voiceId: env.VOICE_VOICE_ID || 'tiffany',
    allowedOrigins: (env.VOICE_ALLOWED_ORIGINS || '').split(',').map((o) => o.trim()).filter(Boolean),
    maxSessions: Number(env.VOICE_MAX_SESSIONS || 10),
    maxSessionSeconds: Number(env.VOICE_MAX_SESSION_SECONDS || 900),
    idleSeconds: Number(env.VOICE_IDLE_SECONDS || 120),
    fakeModel: env.VOICE_FAKE_MODEL === '1' && !production,
  }
  if (config.secret.length < 32) throw new Error('POWER_VOICE_SHARED_SECRET must be at least 32 characters.')
  if (production && !config.allowedOrigins.length) throw new Error('VOICE_ALLOWED_ORIGINS is required in production.')
  return config
}

const MAX_AUDIO_FRAME_BYTES = 64 * 1024
const MAX_PROPOSALS = 200
const KICKOFF = 'Hello, I am ready to walk through my home.'

export function createVoiceServer(config, { client } = {}) {
  const bedrock = client || (config.fakeModel
    ? createFakeSonicClient()
    : new BedrockRuntimeClient({
      region: config.region,
      requestHandler: new NodeHttp2Handler({ requestTimeout: 300000, sessionTimeout: 300000, disableConcurrentStreams: false, maxConcurrentStreams: 20 }),
    }))
  const activeByAccount = new Map()
  let active = 0

  const server = createServer((req, res) => {
    if (req.url === '/health') {
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ status: 'ok', sessions: active }))
      return
    }
    res.writeHead(404)
    res.end()
  })
  const wss = new WebSocketServer({ noServer: true, maxPayload: MAX_AUDIO_FRAME_BYTES })

  server.on('upgrade', (req, socket, head) => {
    const url = new URL(req.url, 'http://voice.local')
    const reject = (status, reason) => {
      socket.write(`HTTP/1.1 ${status} ${reason}\r\nConnection: close\r\n\r\n`)
      socket.destroy()
    }
    if (url.pathname !== config.path) return reject(404, 'Not Found')
    if (config.allowedOrigins.length && !config.allowedOrigins.includes(req.headers.origin || '')) return reject(403, 'Forbidden')
    const claims = verifyVoiceToken(url.searchParams.get('token'), config.secret)
    if (!claims) return reject(401, 'Unauthorized')
    if (active >= config.maxSessions) return reject(503, 'Busy')
    if (activeByAccount.has(claims.account)) return reject(409, 'Conflict')
    wss.handleUpgrade(req, socket, head, (ws) => runSession(ws, claims))
  })

  function runSession(ws, claims) {
    active += 1
    activeByAccount.set(claims.account, true)
    const send = (message) => {
      if (ws.readyState === ws.OPEN) ws.send(JSON.stringify(message))
    }
    let inventory = []
    let proposals = 0
    let conversation = null
    let finished = false
    let idleTimer = null
    const resetIdle = () => {
      clearTimeout(idleTimer)
      idleTimer = setTimeout(() => finish('We stopped because it went quiet for a while.'), config.idleSeconds * 1000)
    }
    const hardStop = setTimeout(() => finish('That is the longest one conversation can run. Start again to keep going.'), config.maxSessionSeconds * 1000)

    async function finish(reason) {
      if (finished) return
      finished = true
      clearTimeout(idleTimer)
      clearTimeout(hardStop)
      if (reason) send({ type: 'status', message: reason })
      try {
        await conversation?.close()
      } catch {
        // Closing a stream that already ended is fine.
      }
      active -= 1
      activeByAccount.delete(claims.account)
      send({ type: 'ended' })
      ws.close()
    }

    async function onToolUse(name, input) {
      if (name === 'typical_watts') return typicalWatts(input?.appliance)
      if (name === 'current_inventory') return { items: inventory.slice(0, 100) }
      if (name === 'propose_item') {
        if (proposals >= MAX_PROPOSALS) return { error: 'The list is full. Ask the customer to save what is there first.' }
        const { item, error } = cleanProposal(input)
        if (error) return { error }
        proposals += 1
        send({ type: 'proposal', item: { ...item, id: `p${proposals}` } })
        return { status: 'shown to the customer to check and save', items_on_list: proposals }
      }
      return { error: 'Unknown tool.' }
    }

    ws.on('message', async (data, isBinary) => {
      resetIdle()
      if (isBinary) {
        if (conversation && data.length && data.length % 2 === 0) conversation.sendAudio(Buffer.from(data).toString('base64'))
        return
      }
      let message
      try {
        message = JSON.parse(data.toString('utf8'))
      } catch {
        return
      }
      if (message.type === 'start' && !conversation) {
        inventory = Array.isArray(message.inventory) ? message.inventory.slice(0, 200).map((entry) => ({
          label: String(entry?.label || '').slice(0, 120),
          quantity: Number(entry?.quantity) || 1,
          watts_each: Number(entry?.watts_each) || 0,
          always_on: Boolean(entry?.always_on),
        })) : []
        conversation = new SonicConversation({
          client: bedrock,
          modelId: config.modelId,
          voiceId: config.voiceId,
          systemPrompt: SYSTEM_PROMPT,
          tools: TOOL_SPECS,
          onToolUse,
          onEvent: (event) => {
            if (event.type === 'ended') {
              if (!finished) finish()
              return
            }
            if (event.type === 'transcript' && event.role === 'user' && event.text.trim() === KICKOFF) return
            send(event)
          },
        })
        try {
          await conversation.start()
          send({ type: 'ready' })
          conversation.sendUserText(KICKOFF)
        } catch (error) {
          send({ type: 'error', message: 'The voice service could not start. Try again in a minute.', detail: String(error?.name || error) })
          finish()
        }
      } else if (message.type === 'text' && conversation) {
        const text = String(message.text || '').trim().slice(0, 500)
        if (!text) return
        if (!isInventoryTopic(text)) {
          send({ type: 'transcript', role: 'assistant', text: OFF_TOPIC_REPLY, offTopic: true })
          return
        }
        conversation.sendUserText(text)
      } else if (message.type === 'stop') {
        finish()
      }
    })
    ws.on('close', () => finish())
    ws.on('error', () => finish())
    resetIdle()
  }

  return { server, wss, stats: () => ({ active, accounts: [...activeByAccount.keys()] }) }
}

if (import.meta.url === pathToFileURL(process.argv[1] || '').href) {
  const config = loadConfig()
  const { server } = createVoiceServer(config)
  server.listen(config.port, config.host, () => {
    console.log(JSON.stringify({ event: 'voice.listening', host: config.host, port: config.port, model: config.modelId, fake: config.fakeModel }))
  })
}

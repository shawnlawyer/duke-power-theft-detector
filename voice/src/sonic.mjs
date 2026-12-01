import { randomUUID } from 'node:crypto'
import { InvokeModelWithBidirectionalStreamCommand } from '@aws-sdk/client-bedrock-runtime'

// One spoken conversation with Amazon Nova Sonic over InvokeModelWithBidirectionalStream.
// Event shapes follow the Nova 2 Sonic input/output event reference.

export const INPUT_SAMPLE_RATE = 16000
export const OUTPUT_SAMPLE_RATE = 24000

class EventQueue {
  constructor() {
    this.items = []
    this.waiting = null
    this.closed = false
  }
  push(event) {
    if (this.closed) return
    const chunk = { chunk: { bytes: new TextEncoder().encode(JSON.stringify({ event })) } }
    if (this.waiting) {
      const resolve = this.waiting
      this.waiting = null
      resolve({ value: chunk, done: false })
    } else {
      this.items.push(chunk)
    }
  }
  close() {
    this.closed = true
    if (this.waiting) {
      const resolve = this.waiting
      this.waiting = null
      resolve({ value: undefined, done: true })
    }
  }
  [Symbol.asyncIterator]() {
    return {
      next: () => {
        if (this.items.length) return Promise.resolve({ value: this.items.shift(), done: false })
        if (this.closed) return Promise.resolve({ value: undefined, done: true })
        return new Promise((resolve) => { this.waiting = resolve })
      },
      return: () => {
        this.close()
        return Promise.resolve({ value: undefined, done: true })
      },
    }
  }
}

export function parseGenerationStage(contentStart) {
  try {
    return JSON.parse(contentStart.additionalModelFields || '{}').generationStage || ''
  } catch {
    return ''
  }
}

export class SonicConversation {
  constructor({ client, modelId, voiceId = 'tiffany', systemPrompt, tools = [], onEvent, onToolUse }) {
    this.client = client
    this.modelId = modelId
    this.voiceId = voiceId
    this.systemPrompt = systemPrompt
    this.tools = tools
    this.onEvent = onEvent || (() => {})
    this.onToolUse = onToolUse || (async () => ({}))
    this.promptName = randomUUID()
    this.audioContentName = randomUUID()
    this.queue = new EventQueue()
    this.contentRoles = new Map()
    this.closed = false
    this.usage = { input: 0, output: 0 }
  }

  async start() {
    const q = this.queue
    q.push({
      sessionStart: {
        inferenceConfiguration: { maxTokens: 1024, topP: 0.9, temperature: 0.4 },
        turnDetectionConfiguration: { endpointingSensitivity: 'MEDIUM' },
      },
    })
    q.push({
      promptStart: {
        promptName: this.promptName,
        textOutputConfiguration: { mediaType: 'text/plain' },
        audioOutputConfiguration: {
          mediaType: 'audio/lpcm',
          sampleRateHertz: OUTPUT_SAMPLE_RATE,
          sampleSizeBits: 16,
          channelCount: 1,
          voiceId: this.voiceId,
          encoding: 'base64',
          audioType: 'SPEECH',
        },
        toolUseOutputConfiguration: { mediaType: 'application/json' },
        toolConfiguration: { tools: this.tools },
      },
    })
    this.pushText('SYSTEM', this.systemPrompt, false)
    q.push({
      contentStart: {
        promptName: this.promptName,
        contentName: this.audioContentName,
        type: 'AUDIO',
        interactive: true,
        role: 'USER',
        audioInputConfiguration: {
          mediaType: 'audio/lpcm',
          sampleRateHertz: INPUT_SAMPLE_RATE,
          sampleSizeBits: 16,
          channelCount: 1,
          audioType: 'SPEECH',
          encoding: 'base64',
        },
      },
    })
    const response = await this.client.send(new InvokeModelWithBidirectionalStreamCommand({
      modelId: this.modelId,
      body: this.queue,
    }))
    this.readLoop = this.read(response.body).catch((error) => {
      if (!this.closed) this.onEvent({ type: 'error', message: 'The voice service stopped unexpectedly.', detail: String(error?.name || error) })
    }).finally(() => {
      this.closed = true
      this.onEvent({ type: 'ended', usage: this.usage })
    })
  }

  pushText(role, text, interactive) {
    const contentName = randomUUID()
    this.queue.push({
      contentStart: {
        promptName: this.promptName,
        contentName,
        type: 'TEXT',
        interactive,
        role,
        textInputConfiguration: { mediaType: 'text/plain' },
      },
    })
    this.queue.push({ textInput: { promptName: this.promptName, contentName, content: text } })
    this.queue.push({ contentEnd: { promptName: this.promptName, contentName } })
  }

  sendUserText(text) {
    if (this.closed) return
    this.pushText('USER', text, true)
  }

  sendAudio(base64Pcm) {
    if (this.closed) return
    this.queue.push({ audioInput: { promptName: this.promptName, contentName: this.audioContentName, content: base64Pcm } })
  }

  sendToolResult(toolUseId, result) {
    const contentName = randomUUID()
    this.queue.push({
      contentStart: {
        promptName: this.promptName,
        contentName,
        interactive: false,
        type: 'TOOL',
        role: 'TOOL',
        toolResultInputConfiguration: {
          toolUseId,
          type: 'TEXT',
          textInputConfiguration: { mediaType: 'text/plain' },
        },
      },
    })
    this.queue.push({ toolResult: { promptName: this.promptName, contentName, content: JSON.stringify(result) } })
    this.queue.push({ contentEnd: { promptName: this.promptName, contentName } })
  }

  async read(body) {
    for await (const part of body) {
      if (part.chunk?.bytes) {
        let message
        try {
          message = JSON.parse(new TextDecoder().decode(part.chunk.bytes))
        } catch {
          continue
        }
        await this.handle(message.event || {})
      } else {
        const name = Object.keys(part)[0]
        if (name) throw new Error(name)
      }
    }
  }

  async handle(event) {
    if (event.contentStart) {
      const start = event.contentStart
      this.contentRoles.set(start.contentId, { role: start.role, type: start.type, stage: parseGenerationStage(start) })
    } else if (event.textOutput) {
      const info = this.contentRoles.get(event.textOutput.contentId) || {}
      const text = String(event.textOutput.content || '')
      if (/^\s*\{\s*"interrupted"\s*:\s*true\s*\}\s*$/.test(text)) {
        this.onEvent({ type: 'interrupt' })
        return
      }
      // USER text is what the customer said; ASSISTANT FINAL text is what was actually spoken.
      if (info.role === 'USER' || info.stage === 'FINAL') {
        this.onEvent({ type: 'transcript', role: info.role === 'USER' ? 'user' : 'assistant', text })
      }
    } else if (event.audioOutput) {
      this.onEvent({ type: 'audio', data: event.audioOutput.content })
    } else if (event.toolUse) {
      const { toolName, toolUseId, content } = event.toolUse
      let input = {}
      try {
        input = JSON.parse(content || '{}')
      } catch {
        input = {}
      }
      let result
      try {
        result = await this.onToolUse(toolName, input)
      } catch {
        result = { error: 'That did not work. Ask the customer to try again.' }
      }
      this.sendToolResult(toolUseId, result)
    } else if (event.contentEnd) {
      if (event.contentEnd.stopReason === 'INTERRUPTED') this.onEvent({ type: 'interrupt' })
    } else if (event.usageEvent) {
      this.usage = {
        input: Number(event.usageEvent.totalInputTokens) || this.usage.input,
        output: Number(event.usageEvent.totalOutputTokens) || this.usage.output,
      }
    }
  }

  async close() {
    if (this.closed) return
    this.closed = true
    const q = this.queue
    q.push({ contentEnd: { promptName: this.promptName, contentName: this.audioContentName } })
    q.push({ promptEnd: { promptName: this.promptName } })
    q.push({ sessionEnd: {} })
    q.close()
    await Promise.race([this.readLoop, new Promise((resolve) => setTimeout(resolve, 3000))])
  }
}

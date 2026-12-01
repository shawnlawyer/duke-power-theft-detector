// A stand-in for Bedrock used by tests and local previews (VOICE_FAKE_MODEL=1).
// It reads the real input events and answers with the real output event shapes.

function out(event) {
  return { chunk: { bytes: new TextEncoder().encode(JSON.stringify({ event })) } }
}

export function createFakeSonicClient({ log = [] } = {}) {
  return {
    log,
    async send(command) {
      const input = command.input.body
      async function* responses() {
        const pendingTools = new Map()
        let audioFrames = 0
        let turn = 0
        let contentRoles = new Map()
        let toolResultWaiting = null
        const ids = { sessionId: 'fake-session', promptName: '', completionId: 'fake-completion' }
        const say = function* (role, stage, text) {
          turn += 1
          const contentId = `c${turn}`
          yield out({ contentStart: { ...ids, contentId, type: 'TEXT', role, additionalModelFields: JSON.stringify({ generationStage: stage }), textOutputConfiguration: { mediaType: 'text/plain' } } })
          yield out({ textOutput: { ...ids, contentId, content: text } })
          yield out({ contentEnd: { ...ids, contentId, stopReason: 'END_TURN', type: 'TEXT' } })
        }
        const speak = function* () {
          turn += 1
          const contentId = `a${turn}`
          yield out({ contentStart: { ...ids, contentId, type: 'AUDIO', role: 'ASSISTANT' } })
          yield out({ audioOutput: { ...ids, contentId, content: Buffer.alloc(960).toString('base64') } })
          yield out({ contentEnd: { ...ids, contentId, stopReason: 'END_TURN', type: 'AUDIO' } })
        }
        const answerUser = function* (text) {
          yield* say('USER', 'FINAL', text)
          if (/freezer/i.test(text)) {
            turn += 1
            const contentId = `t${turn}`
            const toolUseId = `tool-${turn}`
            pendingTools.set(toolUseId, 'propose_item')
            yield out({ contentStart: { ...ids, contentId, type: 'TOOL', role: 'TOOL' } })
            yield out({ toolUse: { ...ids, contentId, toolName: 'propose_item', toolUseId, content: JSON.stringify({ label: 'Chest freezer', room: 'Garage', quantity: 1, watts_each: 100, always_on: true, confidence: 'typical_estimate' }) } })
            yield out({ contentEnd: { ...ids, contentId, stopReason: 'TOOL_USE', type: 'TOOL' } })
          } else {
            yield* say('ASSISTANT', 'FINAL', 'Which room are you in?')
            yield* speak()
          }
        }
        for await (const part of input) {
          const event = JSON.parse(new TextDecoder().decode(part.chunk.bytes)).event
          log.push(Object.keys(event)[0])
          if (event.promptStart) ids.promptName = event.promptStart.promptName
          if (event.contentStart) contentRoles.set(event.contentStart.contentName, event.contentStart)
          if (event.textInput) {
            const start = contentRoles.get(event.textInput.contentName)
            if (start?.role === 'USER') yield* answerUser(event.textInput.content)
          }
          if (event.audioInput) {
            audioFrames += 1
            if (audioFrames === 5) yield* answerUser('I have a chest freezer in the garage')
          }
          if (event.toolResult) {
            const start = contentRoles.get(event.toolResult.contentName)
            const id = start?.toolResultInputConfiguration?.toolUseId
            if (pendingTools.has(id)) {
              pendingTools.delete(id)
              yield* say('ASSISTANT', 'FINAL', 'The chest freezer is on your list to check.')
              yield* speak()
            }
          }
          if (event.sessionEnd) break
        }
        yield out({ completionEnd: { ...ids, stopReason: 'END_TURN' } })
      }
      return { body: responses() }
    },
  }
}

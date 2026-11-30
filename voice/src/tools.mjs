// Tools the voice model may call. None of them saves anything: proposals go to the
// customer's screen, and only the customer's Save button writes to the app.

import { readFileSync } from 'node:fs'

// The household appliance list is shared with the app (static/appliances.json).
// Anything the guide proposes must be one of these appliances.
const CATALOG_PATH = process.env.VOICE_CATALOG_PATH || new URL('../../static/appliances.json', import.meta.url)
export const CATALOG = JSON.parse(readFileSync(CATALOG_PATH, 'utf8')).items.map((item) => ({
  label: item.label,
  watts: item.watts_each,
  always_on: item.always_on,
  words: [item.label.toLowerCase(), ...(item.words || []).map((word) => word.toLowerCase())],
}))

const ROOM_WORDS = ['kitchen', 'garage', 'basement', 'attic', 'bedroom', 'bathroom', 'living room', 'den', 'office', 'laundry',
  'utility room', 'closet', 'porch', 'deck', 'yard', 'barn', 'shed', 'shop', 'workshop', 'crawlspace', 'crawl space',
  'outside', 'upstairs', 'downstairs', 'hallway', 'dining room', 'family room', 'mudroom', 'pantry', 'greenhouse', 'room', 'house', 'home']
const REPLY_WORDS = ['yes', 'yeah', 'yep', 'no', 'nope', 'not sure', "don't know", 'done', 'finished', 'that is all', "that's all",
  'next', 'skip', 'all day', 'all the time', 'always', 'sometimes', 'summer', 'winter', 'watts', 'watt', 'amps', 'volts', 'label',
  'old', 'new', 'years', 'gallon', 'ton', 'btu']

function normalize(text) {
  return ` ${String(text || '').toLowerCase().replace(/[^a-z0-9/+.'-]+/g, ' ').trim()} `
}

export function matchAppliance(text) {
  const phrase = normalize(text)
  let best = null
  for (const item of CATALOG) {
    for (const word of item.words) {
      if (phrase.includes(` ${word} `) && (!best || word.length > best.word.length)) best = { word, item }
    }
  }
  return best ? best.item : null
}

// Typed messages must be about the home's appliances or rooms, or a short reply to the guide's question.
export function isInventoryTopic(text) {
  const phrase = normalize(text)
  if (!phrase.trim()) return false
  if (matchAppliance(phrase)) return true
  if (/\d/.test(phrase)) return true
  if ([...ROOM_WORDS, ...REPLY_WORDS].some((word) => phrase.includes(` ${word} `))) return true
  return phrase.trim().split(' ').length <= 3
}

export function typicalWatts(appliance) {
  const item = matchAppliance(appliance)
  if (!item) return { found: false, advice: 'That is not on the household appliance list. Ask the customer to describe the plugged-in appliance another way.' }
  return { found: true, label: item.label, typical_watts: item.watts, usually_always_on: item.always_on }
}

const CONFIDENCE = new Set(['from_label', 'customer_said', 'typical_estimate'])

// Returns { item } when usable, or { error } to send back to the model.
export function cleanProposal(input) {
  if (!input || typeof input !== 'object') return { error: 'Send the item as an object.' }
  const said = typeof input.label === 'string' ? input.label.trim().replace(/\s+/g, ' ').slice(0, 120) : ''
  if (!said) return { error: 'Every item needs a short name.' }
  const appliance = matchAppliance(said)
  if (!appliance) return { error: `"${said}" is not on the household appliance list, so it was not shown. Ask what plugged-in appliance it is, using a common name.` }
  const label = appliance.label
  const room = typeof input.room === 'string' ? input.room.trim().replace(/\s+/g, ' ').slice(0, 60) : ''
  const quantity = input.quantity === undefined || input.quantity === null ? 1 : Number(input.quantity)
  if (!Number.isInteger(quantity) || quantity < 1 || quantity > 1000) return { error: 'Quantity must be a whole number from 1 to 1000.' }
  const watts = Number(input.watts_each)
  if (!Number.isFinite(watts) || watts < 1 || watts > 1000000) return { error: 'watts_each must be a number from 1 to 1,000,000. Use typical_watts if unsure.' }
  if (input.always_on !== undefined && typeof input.always_on !== 'boolean') return { error: 'always_on must be true or false.' }
  const confidence = CONFIDENCE.has(input.confidence) ? input.confidence : 'typical_estimate'
  const extra = typeof input.notes === 'string' ? input.notes.trim() : ''
  const notes = [said.toLowerCase() !== label.toLowerCase() ? `Described as "${said}"` : '', extra].filter(Boolean).join('. ').slice(0, 300)
  return {
    item: {
      label,
      room,
      quantity,
      watts_each: Math.round(watts),
      always_on: Boolean(input.always_on),
      confidence,
      notes,
    },
  }
}

export const TOOL_SPECS = [
  {
    toolSpec: {
      name: 'propose_item',
      description: 'Put one household electrical item on the customer\'s screen for them to check and save. Call once per distinct item as soon as you know its name and a wattage. This does not save anything.',
      inputSchema: {
        json: JSON.stringify({
          type: 'object',
          properties: {
            label: { type: 'string', description: 'Short item name, like "Chest freezer".' },
            room: { type: 'string', description: 'Room or area, like "Garage".' },
            quantity: { type: 'integer', description: 'How many identical units. Default 1.' },
            watts_each: { type: 'number', description: 'Running watts for one unit.' },
            always_on: { type: 'boolean', description: 'True if it runs or cycles all day and night, like a fridge.' },
            confidence: { type: 'string', enum: ['from_label', 'customer_said', 'typical_estimate'] },
            notes: { type: 'string', description: 'Anything useful the customer said, like age or season.' },
          },
          required: ['label', 'watts_each'],
        }),
      },
    },
  },
  {
    toolSpec: {
      name: 'typical_watts',
      description: 'Look up a typical running wattage for a common appliance when the customer does not know it.',
      inputSchema: {
        json: JSON.stringify({
          type: 'object',
          properties: { appliance: { type: 'string' } },
          required: ['appliance'],
        }),
      },
    },
  },
  {
    toolSpec: {
      name: 'current_inventory',
      description: 'List the items already saved for this home, so you do not ask about them again.',
      inputSchema: { json: JSON.stringify({ type: 'object', properties: {} }) },
    },
  },
]

export const OFF_TOPIC_REPLY = 'I can only help list the appliances and plugged-in equipment in your home. What room are you in?'

export const SYSTEM_PROMPT = [
  'You are the Home Energy Watch home inventory guide. Your only job is to help a homeowner list the plugged-in appliances and electrical equipment in their home as they walk room to room.',
  `If the customer asks or says anything that is not about their home's appliances, rooms, or electrical equipment, do not answer it. Reply only: "${OFF_TOPIC_REPLY}"`,
  'Do not give advice, opinions, news, or general knowledge, and do not discuss bills, neighbors, theft, or who uses power.',
  'Keep every spoken reply to one or two short sentences. Ask one question at a time.',
  'Start by asking which room or area they are in. Cover big loads first: heating and cooling, water heater, dryer, range, EV charger, pumps, freezers, then smaller always-on items.',
  `Only these appliances can be listed: ${CATALOG.map((item) => item.label).join('; ')}.`,
  'As soon as you know an appliance and a reasonable wattage, call propose_item with the closest name from that list. If the customer does not know the wattage, call typical_watts and say it is an estimate. If they read a label, prefer that number and set confidence to from_label.',
  'If propose_item returns an error, the item was not shown: ask the customer to describe the appliance another way.',
  'Call current_inventory near the start so you do not repeat items already saved.',
  'After proposing an item, say briefly that it is on their list to check. Never say anything was saved: the customer saves items themselves.',
  'When the customer says they are done, briefly recap how many items are on the list and remind them to check and save.',
].join(' ')

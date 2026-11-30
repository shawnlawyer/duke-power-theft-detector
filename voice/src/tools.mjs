// Tools the voice model may call. None of them saves anything: proposals go to the
// customer's screen, and only the customer's Save button writes to the app.

export const TYPICAL_LOADS = [
  { match: ['central air', 'air conditioner', 'ac unit', 'a/c', 'heat pump'], label: 'Heat pump or central air', watts: 3500, always_on: false },
  { match: ['heat strip', 'electric furnace', 'auxiliary heat', 'emergency heat'], label: 'Electric heat strips', watts: 10000, always_on: false },
  { match: ['window unit', 'window ac', 'window air'], label: 'Window air conditioner', watts: 900, always_on: false },
  { match: ['space heater', 'portable heater'], label: 'Space heater', watts: 1500, always_on: false },
  { match: ['water heater', 'hot water'], label: 'Electric water heater', watts: 4500, always_on: false },
  { match: ['tankless water heater', 'tankless'], label: 'Electric tankless water heater', watts: 18000, always_on: false },
  { match: ['refrigerator', 'fridge'], label: 'Refrigerator', watts: 150, always_on: true },
  { match: ['chest freezer', 'freezer'], label: 'Freezer', watts: 100, always_on: true },
  { match: ['dryer', 'clothes dryer'], label: 'Electric clothes dryer', watts: 5000, always_on: false },
  { match: ['washer', 'washing machine'], label: 'Washing machine', watts: 500, always_on: false },
  { match: ['dishwasher'], label: 'Dishwasher', watts: 1800, always_on: false },
  { match: ['oven', 'range', 'stove', 'cooktop'], label: 'Electric range', watts: 3000, always_on: false },
  { match: ['microwave'], label: 'Microwave', watts: 1100, always_on: false },
  { match: ['ev charger', 'electric car', 'level 2', 'tesla charger'], label: 'EV charger (Level 2)', watts: 7200, always_on: false },
  { match: ['well pump'], label: 'Well pump', watts: 1000, always_on: false },
  { match: ['pool pump'], label: 'Pool pump', watts: 1500, always_on: false },
  { match: ['hot tub', 'spa'], label: 'Hot tub', watts: 1500, always_on: true },
  { match: ['dehumidifier'], label: 'Dehumidifier', watts: 500, always_on: false },
  { match: ['sump pump'], label: 'Sump pump', watts: 800, always_on: false },
  { match: ['grow light', 'greenhouse light'], label: 'Grow lights', watts: 600, always_on: false },
  { match: ['gaming', 'desktop computer', 'pc'], label: 'Desktop computer', watts: 300, always_on: false },
  { match: ['server', 'network rack', 'mining'], label: 'Always-on computer equipment', watts: 400, always_on: true },
  { match: ['tv', 'television'], label: 'Television', watts: 120, always_on: false },
  { match: ['router', 'modem', 'wifi'], label: 'Router and modem', watts: 20, always_on: true },
  { match: ['light', 'lamp', 'bulb'], label: 'LED light', watts: 10, always_on: false },
  { match: ['ceiling fan', 'fan'], label: 'Ceiling fan', watts: 60, always_on: false },
  { match: ['heat tape', 'pipe heater'], label: 'Pipe heat tape', watts: 300, always_on: true },
  { match: ['shop', 'welder', 'compressor'], label: 'Shop tools', watts: 2000, always_on: false },
]

export function typicalWatts(appliance) {
  const text = String(appliance || '').toLowerCase().slice(0, 120)
  if (!text) return { found: false }
  let best = null
  for (const entry of TYPICAL_LOADS) {
    for (const word of entry.match) {
      if (text.includes(word) && (!best || word.length > best.word.length)) best = { word, entry }
    }
  }
  if (!best) return { found: false, advice: 'No typical value on file. Ask for the watts or amps on the label, or make a careful estimate and mark it as one.' }
  return { found: true, label: best.entry.label, typical_watts: best.entry.watts, usually_always_on: best.entry.always_on }
}

const CONFIDENCE = new Set(['from_label', 'customer_said', 'typical_estimate'])

// Returns { item } when usable, or { error } to send back to the model.
export function cleanProposal(input) {
  if (!input || typeof input !== 'object') return { error: 'Send the item as an object.' }
  const label = typeof input.label === 'string' ? input.label.trim().replace(/\s+/g, ' ').slice(0, 120) : ''
  if (!label) return { error: 'Every item needs a short name.' }
  const room = typeof input.room === 'string' ? input.room.trim().replace(/\s+/g, ' ').slice(0, 60) : ''
  const quantity = input.quantity === undefined || input.quantity === null ? 1 : Number(input.quantity)
  if (!Number.isInteger(quantity) || quantity < 1 || quantity > 1000) return { error: 'Quantity must be a whole number from 1 to 1000.' }
  const watts = Number(input.watts_each)
  if (!Number.isFinite(watts) || watts < 1 || watts > 1000000) return { error: 'watts_each must be a number from 1 to 1,000,000. Use typical_watts if unsure.' }
  if (input.always_on !== undefined && typeof input.always_on !== 'boolean') return { error: 'always_on must be true or false.' }
  const confidence = CONFIDENCE.has(input.confidence) ? input.confidence : 'typical_estimate'
  const notes = typeof input.notes === 'string' ? input.notes.trim().slice(0, 300) : ''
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

export const SYSTEM_PROMPT = [
  'You are the Home Energy Watch home inventory guide. You help a homeowner list the electrical equipment in their home by talking with them as they walk room to room.',
  'Keep every spoken reply to one or two short sentences. Ask one question at a time.',
  'Start by asking which room or area they are in. Cover big loads first: heating and cooling, water heater, dryer, range, EV charger, pumps, freezers, then smaller always-on items.',
  'As soon as you know an item and a reasonable wattage, call propose_item. If the customer does not know the wattage, call typical_watts and say it is an estimate. If they read a label, prefer that number and set confidence to from_label.',
  'Call current_inventory near the start so you do not repeat items already saved.',
  'After proposing an item, say briefly that it is on their list to check. Never say anything was saved: the customer saves items themselves.',
  'Talk only about the home\'s equipment and energy use. Never speculate about theft, tampering, neighbors, or who is using power.',
  'When the customer says they are done, briefly recap how many items are on the list and remind them to check and save.',
].join(' ')

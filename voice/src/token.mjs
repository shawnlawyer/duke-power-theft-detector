import { createHmac, timingSafeEqual } from 'node:crypto'

// Tokens are issued by the app (app.py issue_voice_token): base64url(JSON claims) + "." + hex HMAC-SHA256.
// Each token works once, for one account, for two minutes.

const usedNonces = new Map()

function forgetExpiredNonces(now) {
  for (const [nonce, expires] of usedNonces) {
    if (expires < now) usedNonces.delete(nonce)
  }
}

export function verifyVoiceToken(token, secret, { now = Math.floor(Date.now() / 1000), consume = true } = {}) {
  if (typeof token !== 'string' || token.length > 2000 || !secret) return null
  const parts = token.split('.')
  if (parts.length !== 2) return null
  const [body, signature] = parts
  if (!/^[A-Za-z0-9_-]+$/.test(body) || !/^[0-9a-f]{64}$/.test(signature)) return null
  const expected = createHmac('sha256', secret).update(body).digest('hex')
  if (!timingSafeEqual(Buffer.from(signature, 'hex'), Buffer.from(expected, 'hex'))) return null
  let claims
  try {
    claims = JSON.parse(Buffer.from(body, 'base64url').toString('utf8'))
  } catch {
    return null
  }
  if (!claims || typeof claims !== 'object') return null
  const { acct, sub, iat, exp, nonce } = claims
  if (typeof acct !== 'string' || !acct || acct.length > 100) return null
  if (typeof sub !== 'string' || !sub || sub.length > 100) return null
  if (!Number.isInteger(iat) || !Number.isInteger(exp) || typeof nonce !== 'string' || !nonce) return null
  if (exp < now || iat > now + 30 || exp - iat > 600) return null
  forgetExpiredNonces(now)
  if (usedNonces.has(nonce)) return null
  if (consume) usedNonces.set(nonce, exp)
  return { account: acct, subject: sub, expiresAt: exp }
}

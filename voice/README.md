# Voice home inventory service

A small Node service that connects a customer's microphone to Amazon Nova 2.5 Sonic
(Bedrock `InvokeModelWithBidirectionalStream`) so they can describe their home out loud.
The model proposes inventory items; the customer checks them and presses Save in the app,
which writes them through `/api/load-items/confirm`. This service never writes to the
database and keeps no audio.

## How a session works

1. The Inventory page asks the app for a session (`POST /api/voice/session`). The app checks
   the sign-in and account, then returns a two-minute, single-use token signed with
   `POWER_VOICE_SHARED_SECRET`, plus the account's current inventory.
2. The browser opens `wss://…/voice?token=…` here. The token, the page origin, one session
   per account, and a global session limit are checked before the upgrade.
3. Microphone audio (16 kHz, 16-bit mono) streams to Sonic; spoken replies (24 kHz) and
   live transcripts stream back. Sonic can call three tools: `propose_item` (puts a card on
   the customer's screen), `typical_watts`, and `current_inventory`.
4. The guide only talks about the home's plugged-in appliances. It can list only appliances on
   the shared list in `static/appliances.json` (the same list behind the Inventory form); anything
   else is refused and never shown. Typed messages that are not about appliances or rooms get a
   fixed reply and never reach the model. Saving also rejects anything not on the list.
5. Sessions end on Finish, after `VOICE_IDLE_SECONDS` of silence, or after
   `VOICE_MAX_SESSION_SECONDS`.

## Settings

App (`deploy/ec2/.env.production`):

| Name | Value |
| --- | --- |
| `POWER_VOICE_ENABLED` | `true` to show the panel |
| `POWER_VOICE_URL` | `wss://app.homeenergywatch.com/voice` (must be `wss://` in production) |
| `POWER_VOICE_SHARED_SECRET` | random, 32+ characters, same value as the voice service |
| `POWER_VOICE_ALLOWED_EMAILS` | optional comma list; when set, only these sign-ins see voice |

Voice service:

| Name | Default |
| --- | --- |
| `POWER_VOICE_SHARED_SECRET` | required |
| `VOICE_ALLOWED_ORIGINS` | required in production, e.g. `https://app.homeenergywatch.com` |
| `VOICE_MODEL_ID` | `amazon.nova-2-5-sonic` |
| `VOICE_VOICE_ID` | `tiffany` |
| `VOICE_BEDROCK_REGION` | `us-east-1` |
| `VOICE_HOST` / `VOICE_PORT` / `VOICE_PATH` | `127.0.0.1` / `8790` / `/voice` |
| `VOICE_MAX_SESSIONS` | `10` (Bedrock's default limit is 20 concurrent per account and Region) |
| `VOICE_IDLE_SECONDS` / `VOICE_MAX_SESSION_SECONDS` | `120` / `900` |
| `VOICE_FAKE_MODEL` | `1` for a local preview without AWS (ignored in production) |

## AWS permission

The instance role needs `bedrock:InvokeModelWithBidirectionalStream` on
`arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-2-5-sonic`, and model access for
Nova 2.5 Sonic enabled in the Bedrock console.

## Running

```
cd voice && npm ci && npm test
docker build -f voice/Dockerfile -t home-energy-watch-voice:current .
docker run -d --name home-energy-watch-voice --restart unless-stopped \
  -p 127.0.0.1:8790:8790 -e VOICE_HOST=0.0.0.0 \
  -e POWER_VOICE_SHARED_SECRET=… -e VOICE_ALLOWED_ORIGINS=https://app.homeenergywatch.com \
  home-energy-watch-voice:current
```

The TLS proxy in front of the app must forward `/voice` to `127.0.0.1:8790` with WebSocket
upgrade headers (`Upgrade`, `Connection`) and a read timeout of at least 15 minutes.

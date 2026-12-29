# AI call agent

[![CI](https://github.com/nzrsvt/ai-call-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/nzrsvt/ai-call-agent/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A phone assistant that answers calls, places them, and works through whole call lists. You can interrupt it, and it looks up prices instead of guessing them. After a campaign call it works out what was agreed and tells your CRM.

Asterisk handles the phone line, OpenAI Realtime listens and decides what to say, and a separate text-to-speech engine provides the voice. PostgreSQL holds the call queue, and Celery with Redis reads the transcripts and delivers webhooks.

https://github.com/user-attachments/assets/844dcce6-b42c-4242-b0db-e684b9ccb81a

**Turn the sound on**, the player starts muted. The call in it is an unedited recording with the real OpenAI model, and the caller is simulated. The rest of the campaign uses scripted test people.

## Try it

Both demos run on your machine with no API keys, no Docker and no phone system.

**One call:**

```bash
git clone https://github.com/nzrsvt/ai-call-agent && cd ai-call-agent
pip install -e .
call-agent demo
```

```text
  0.0s   agent: Thank you for calling Nordlight Bikes. I am Olivia, an AI assistant. How can I help?
  6.4s  caller: What are your opening hours?
  8.4s   agent: We are open Monday to Saturday, from nine to six.  [interrupted]
  9.9s  caller: And how much is the gravel bike?
 12.2s   agent: The Aurora Gravel Bike costs 1290 euros.
 16.3s   agent: It is in stock.
```

Add `--openai` to talk to the real model with real voices. It needs `OPENAI_API_KEY` and costs a few cents.

The demo saves a stereo recording to `recordings/`. With [espeak-ng](https://github.com/espeak-ng/espeak-ng) installed you hear speech, otherwise beeps. A simulated caller connects over the same TCP protocol as Asterisk, so networking, turn taking and interruptions are real. Without `--openai` the model is replaced by a script that detects speech but does not recognise words.

**A campaign:**

```bash
call-agent campaign-demo
```

Open http://127.0.0.1:8000/#demo and press Start. The agent calls 18 simulated customers of a bike shop, three at a time. Some are busy, some never answer, one asks not to be called again. It takes about a minute. The people, the model and the CRM are simulated here. The queue, retries, audio connections, transcripts and signed webhooks are the real code, with SQLite and in-process jobs in place of PostgreSQL and Celery.

## How it works

```mermaid
flowchart TB
    Phone <-->|SIP / RTP| Asterisk
    Asterisk <-->|AMI, AudioSocket| Agent[Agent: API, dispatcher, calls]
    Panel[Panel or API client] --> Agent
    Agent -->|jobs| Redis[(Redis)]
    Agent <-->|queue, transcripts| DB[(PostgreSQL)]
    Agent <-->|audio, tool calls| Realtime[OpenAI Realtime]
    Agent -->|sentences| TTS[Text to speech]
    Redis --> Worker[Celery worker]
    Worker -->|signed webhook| CRM
    Worker -->|transcript| Analysis[OpenAI, fixed schema]
    Worker <-->|results| DB
```

### On a call

| Problem | Solution |
|---|---|
| Callers interrupt | Speech recognition, synthesis and playback are separate tasks. An interruption cancels synthesis in progress and clears the playback buffer. In the call above the agent went quiet 0.23 s after the caller started ([`session.py`](src/call_agent/session.py)) |
| Waiting for the full answer is slow | The answer is cut into sentences as it streams, and each is synthesised at once ([`sentences.py`](src/call_agent/sentences.py)) |
| Silence after the callee says "hello" | For outbound calls the model connection and the greeting are ready before the phone rings ([`service.py`](src/call_agent/service.py)) |
| Parallel calls mixing up their context | Every call has one UUID from the API request through Asterisk to the audio connection |
| Asterisk may send no audio while the caller is silent | Gaps are filled with silence, otherwise the end of a phrase is never detected |
| Transcripts claiming more than was said | A sentence is logged when it is played, not when it is generated, and marked if it was cut off |
| Toll fraud | The API needs a key, dials only allowed prefixes and limits simultaneous calls |

### In a campaign

| Problem | Solution |
|---|---|
| The server dies in the middle of a call | A call holds a lease that is renewed while it runs. If the lease runs out, the person is **not** called again automatically: they may have been talking to us. They wait for a decision in the panel ([`campaigns.py`](src/call_agent/campaigns.py)) |
| Two campaigns want the same number | A contact is claimed with `FOR UPDATE SKIP LOCKED`, and a unique index allows one active call per number |
| Busy, no answer, voicemail | Each has its own delay, up to a set number of attempts, and only within the campaign's hours and time zone. If the phone system itself is down, nobody loses an attempt |
| The model invents a result | It must quote the caller. Code checks that the caller really said it, otherwise a person decides ([`outcome.py`](src/call_agent/outcome.py)) |
| "Don't call me again" | The number is blocked in every campaign and for single calls. Common phrases in English and Ukrainian are also caught without the model |
| The CRM is down | The result and its webhook are saved in one transaction. Delivery is retried with growing pauses |

**Why the queue is in PostgreSQL and not in Redis.** Taking a contact, counting the attempt and creating the call have to happen together or not at all. In one database that is one transaction. Redis only carries "there is work" messages: if they are lost, the dispatcher finds the unfinished jobs in the database and sends them again.

## Run it with a phone

You need Docker and a softphone such as Linphone or MicroSIP.

```bash
cp .env.example .env     # set API_KEY, AMI_SECRET, SIP_PASSWORD and POSTGRES_PASSWORD
docker compose up --build
```

Register the softphone at `127.0.0.1:5060` over UDP, user `1000`, with your `SIP_PASSWORD`, and dial **100**.

To have the agent call you:

```bash
curl -X POST http://127.0.0.1:8000/calls \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"number": "1000", "purpose": "Tell the customer that the repaired bike is ready"}'
```

Number `600` is a built-in test callee that needs no phone. The numbers in [`data/customers.csv`](data/customers.csv) are test people too, so you can run that file as a campaign at http://127.0.0.1:8000. The panel asks for your `API_KEY`.

For real conversations set `BRAIN=openai`, `TTS=openai` and `OPENAI_API_KEY` in `.env`.

## API

All endpoints except `/health` need the `X-API-Key` header. Interactive docs are at `/docs`.

| | |
|---|---|
| `POST /calls` | Place a call |
| `GET /calls` | Call history |
| `GET /calls/{id}` | Status, transcript, interruptions and response times |
| `DELETE /calls/{id}` | Hang up |
| `POST /campaigns` | Create a campaign: purpose, first words, hours, lines, attempts |
| `POST /campaigns/{id}/contacts` | Add people from CSV. Reports every skipped line |
| `POST /campaigns/{id}/start`, `/pause`, `/stop` | Control it. Calls in progress are finished |
| `GET /campaigns`, `GET /campaigns/{id}/contacts` | Progress and results |
| `GET /contacts/{id}` | One person: result, calls, transcripts, webhook delivery |
| `POST /contacts/{id}/decision` | Settle a case that needs a person |
| `GET`, `POST`, `DELETE /do-not-call` | Numbers never to call |

### Webhooks

Set `CRM_URL` and `CRM_SECRET` to receive results as JSON. Check the signature before trusting one:

```python
expected = hmac.new(secret, f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
hmac.compare_digest(expected, headers["X-Webhook-Signature"])
```

`timestamp` is the `X-Webhook-Timestamp` header. A delivery can arrive twice if your answer gets lost, so remember `X-Webhook-Id`.

## Project layout

```text
src/call_agent/
  session.py      one call: listening, thinking, speaking and interruptions
  service.py      call lifecycle, preparation and limits
  campaigns.py    campaign rules: queue, retries, leases, do-not-call
  dispatcher.py   starts the next calls and recovers lost ones
  outcome.py      result of a talk and the checks on it
  analysis.py     transcript to result, with OpenAI or offline
  jobs.py         background jobs and webhooks, worker.py runs them in Celery
  migrations/     database schema (Alembic)
  brain/          OpenAI Realtime, and a scripted stand-in for tests
  tts/            OpenAI, espeak-ng and test tones
  audiosocket.py  Asterisk audio protocol
  ami.py          Asterisk control protocol
  api.py          HTTP API, campaign_api.py for campaigns, panel.html
asterisk/         minimal Asterisk configuration and image
```

## Development

```bash
pip install -e '.[dev]'
pytest
ruff check .
mypy
```

The tests need no keys, network or Docker. They run whole calls against a fake Asterisk Manager and a local WebSocket server standing in for OpenAI, on SQLite by default and on PostgreSQL if `TEST_DATABASE_URL` is set.

CI uses PostgreSQL. It also starts the full Docker stack, places a call through a real Asterisk ([`smoke.sh`](scripts/smoke.sh)), then runs a campaign, kills the agent in the middle of it and checks the result of every person ([`campaign.py`](scripts/campaign.py)).

## Limits

- With OpenAI for both the model and the voice, answers in the recorded call started 1.9 to 2.8 seconds after the caller stopped talking. Half a second of that is the silence needed to be sure that the phrase is over. `response_ms` in the API starts counting once the end of the phrase is detected, so it is lower.
- One agent process handles all calls. Workers can be added freely, but a second agent would need audio connections routed to the right one.
- If the agent stops, calls in progress are cut off. It takes up to 30 seconds after that for them to show up as needing a decision.
- The panel has one shared key and no user accounts.
- Calling people automatically and recording them is regulated in many countries. Recording is off by default, and the agent introduces itself as an AI.

Nordlight Bikes is a fictional company.

## License

MIT

# AI voice agent

[![CI](https://github.com/nzrsvt/ai-voice-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/nzrsvt/ai-voice-agent/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A phone assistant that answers and places real calls. You can interrupt it, and it looks up prices instead of guessing them. Asterisk handles the phone line, OpenAI Realtime listens and decides what to say, and a separate text-to-speech engine provides the voice.

[![A call in which the caller interrupts the agent and asks for a price](docs/call-demo.gif)](docs/call-demo.mp4)

**[Watch with sound](docs/call-demo.mp4)**. This is an unedited recording of the agent with the real OpenAI model. The caller is simulated.

## Try it

A simulated call runs on your machine with no API keys and no phone system:

```bash
git clone https://github.com/nzrsvt/ai-voice-agent && cd ai-voice-agent
pip install -e .
voice-agent demo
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

## How it works

```mermaid
flowchart LR
    Phone <-->|SIP / RTP| Asterisk
    Client[API client] -->|POST /calls| API
    API -->|AMI originate| Asterisk
    Asterisk <-->|AudioSocket, 8 kHz PCM| Session[Call session]
    Session -->|audio| Brain[OpenAI Realtime]
    Brain -->|text, tool calls| Session
    Session -->|sentence| TTS
    TTS -->|audio| Session
    Session --> Catalog[Product catalog]
    Session --> DB[(SQLite)]
```

### Problems worth solving

| Problem | Solution |
|---|---|
| Callers interrupt | Speech recognition, synthesis and playback are separate tasks. An interruption cancels synthesis in progress and clears the playback buffer. In the call above the agent went quiet 0.26 s after the caller started ([`session.py`](src/voice_agent/session.py)) |
| Waiting for the full answer is slow | The answer is cut into sentences as it streams, and each is synthesised at once ([`sentences.py`](src/voice_agent/sentences.py)) |
| Silence after the callee says "hello" | For outbound calls the model connection and the greeting are ready before the phone rings ([`service.py`](src/voice_agent/service.py)) |
| Parallel calls mixing up their context | Every call has one UUID from the API request through Asterisk to the audio connection |
| Asterisk may send no audio while the caller is silent | Gaps are filled with silence, otherwise the end of a phrase is never detected |
| Transcripts claiming more than was said | A sentence is logged when it is played, not when it is generated, and marked if it was cut off |
| Toll fraud | The API needs a key, dials only allowed prefixes and limits simultaneous calls |

## Run it with a phone

You need Docker and a softphone such as Linphone or MicroSIP.

```bash
cp .env.example .env     # set API_KEY, AMI_SECRET and SIP_PASSWORD
docker compose up --build
```

Register the softphone at `127.0.0.1:5060` over UDP, user `1000`, with your `SIP_PASSWORD`, and dial **100**.

To have the agent call you:

```bash
curl -X POST http://127.0.0.1:8000/calls \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"number": "1000", "purpose": "Tell the customer that the repaired bike is ready"}'
```

Number `600` is a built-in test callee that needs no phone.

For real conversations set `BRAIN=openai`, `TTS=openai` and `OPENAI_API_KEY` in `.env`.

## API

All endpoints except `/health` need the `X-API-Key` header. Interactive docs are at `/docs`.

| | |
|---|---|
| `POST /calls` | Place a call |
| `GET /calls` | Call history |
| `GET /calls/{id}` | Status, transcript, interruptions and response times |
| `DELETE /calls/{id}` | Hang up |

## Project layout

```text
src/voice_agent/
  session.py      one call: listening, thinking, speaking and interruptions
  service.py      call lifecycle, preparation and limits
  brain/          OpenAI Realtime, and a scripted stand-in for tests
  tts/            OpenAI, espeak-ng and test tones
  audiosocket.py  Asterisk audio protocol
  ami.py          Asterisk control protocol
  api.py          HTTP API
asterisk/         minimal Asterisk configuration and image
```

## Development

```bash
pip install -e '.[dev]'
pytest
ruff check .
mypy
```

The tests need no keys or network. They run whole calls against a fake Asterisk Manager and a local WebSocket server standing in for OpenAI. CI also starts the full Docker stack and places a call through a real Asterisk ([`scripts/smoke.sh`](scripts/smoke.sh)).

## Limits

- With OpenAI for both the model and the voice, answers in the recorded call started 1.9 to 2.7 seconds after the caller stopped talking. Half a second of that is the silence needed to be sure that the phrase is over. `response_ms` in the API starts counting once the end of the phrase is detected, so it is lower.
- One process handles all calls, and SQLite stores them. Scaling out would need a shared database and call routing.
- Calling people automatically and recording them is regulated in many countries. Recording is off by default, and the agent introduces itself as an AI.

Nordlight Bikes is a fictional company.

## License

MIT

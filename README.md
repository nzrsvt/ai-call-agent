# AI voice agent

A phone assistant that answers and places real calls. Asterisk handles the phone line, OpenAI Realtime listens and decides what to say, and a separate text-to-speech engine provides the voice.

You can hear it in about a minute, with no API keys and no phone system:

```bash
pip install -e .
voice-agent demo
```

```text
  agent: Thank you for calling Nordlight Bikes. I am Olivia, an AI assistant. How can I help?
 caller: What are your opening hours?
  agent: We are open Monday to Saturday, from nine to six.  [interrupted]
 caller: And how much is the gravel bike?
  agent: The Aurora Gravel Bike costs 1290 euros.
  agent: It is in stock.
 caller: Great, thanks and goodbye!
  agent: Thank you for calling.
  agent: Have a nice day!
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

The interesting problems, and where they are solved:

| Problem | Solution |
|---|---|
| Callers interrupt | Speech recognition, synthesis and playback are separate tasks. An interruption cancels synthesis in progress and clears the playback buffer ([`session.py`](src/voice_agent/session.py)) |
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

## Development

```bash
pip install -e '.[dev]'
pytest
ruff check .
```

The tests need no keys or network. They run whole calls against a fake Asterisk Manager and a local WebSocket server standing in for OpenAI.

## Limits

- `response_ms` in scripted mode measures this pipeline only. With OpenAI for both the model and the voice, answers in test calls usually started 0.8 to 1.6 seconds after the caller stopped, with one 4-second outlier in six.
- One process handles all calls, and SQLite stores them. Scaling out would need a shared database and call routing.
- Calling people automatically and recording them is regulated in many countries. Recording is off by default, and the agent introduces itself as an AI.

Nordlight Bikes is a fictional company.

## License

MIT

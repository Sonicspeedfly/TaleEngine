# TaleEngine

A self-hosted AI narrative and character engine with structured long-term memory, built by [CrystalCore Studio](https://taleengine.dev) for game studios, narrative designers and adult (18+) authors of interactive fiction.

**Status:** beta. The web interface is currently in Russian. Website: [taleengine.dev](https://taleengine.dev) · Russian documentation: [README.ru.md](README.ru.md)

## Why

Long AI-driven stories lose facts. Yesterday turns into this morning, a discarded item comes back, a relationship flips. TaleEngine keeps those facts as state outside the chat log and hands the current state back to the model on every turn.

The model ends each reply with service tags describing what changed. The server strips them from the visible text, stores them per reply variant and recalculates the world state from the history, so editing, swiping or deleting a reply updates it.

## Features

- **Horae chronicle, 13 state modules:** story time, scene memory, presence and costume, items, NPCs, affection, plans, relationships, mood, timeline with summaries, recall, custom tables, RPG
- **More memory:** lorebook, long-term facts, and a character diary written in the first person and shared across that character's chats
- **Chats:** swipes, editing, group scenes with an AI director, character cards (PNG/JSON V2), SillyTavern chat import
- **Media:** images, audio, video, Word and PDF attachments; resumable chunked upload for large video and audio
- **Studio mode:** Veo clips, Lyria music and ffmpeg assembly
- **Voice:** ElevenLabs character voices
- **Canvas:** side-by-side documents with version history and DOCX/PDF export
- **Telegram bot** on the same database as the web client
- **Accounts and access control:** access code, user accounts, HTTP Basic Auth
- **Content settings:** adjustable provider safety thresholds, and your own global instructions added before every reply

## Architecture

```
Web client (Vue 3, no build step) ─┐
                                   ├─► FastAPI ──► LiteLLM proxy ──► Vertex AI (Gemini, Veo, Lyria) and others
Telegram bot (aiogram) ────────────┘      │
                                          ├──► ElevenLabs API
                                          └──► SQLite (characters, chats, memory)
```

Model calls are made by the server. Google credentials live in the LiteLLM proxy configuration.

## Quick start

You need Python 3.12 and a running [LiteLLM](https://docs.litellm.ai/) proxy. [`litellm.config.example.yaml`](litellm.config.example.yaml) shows a Vertex AI setup:

```bash
litellm --config config.yaml --port 4000
```

Then start TaleEngine.

**Windows:** double-click `start.bat`.

**Linux:**

```bash
./start.sh
```

**Docker** (the proxy runs on the host):

```bash
cp .env.example .env
docker compose up --build
```

Open the app and set the proxy address in ⚙ → «Подключение» (Connection).

`start.sh` listens on all network interfaces. Before exposing the server to the internet, turn on access control as described in [docs/SECURITY.md](docs/SECURITY.md).

## Content and provider policies

TaleEngine is for adults aged 18 and over. Sexual content involving minors and non-consensual depictions of real people are prohibited.

Provider safety settings for chat are enabled by default on new installations and can be changed by the installation owner. Non-adjustable provider filters always apply. Whoever runs an installation is responsible for following the usage policies of every model and voice provider it connects to.

## Documentation

The documents below are in Russian: [architecture](docs/ARCHITECTURE.md), [API](docs/API.md), [data model](docs/DATA_MODEL.md), [memory](docs/HORAE_STATE.md), [security](docs/SECURITY.md), [development](docs/DEVELOPMENT.md), [changelog](CHANGELOG.md).

## Tests

```bash
python -m pytest -q
```

LLM calls are mocked.

## Credits

The Horae chronicle is a server-side port of [SillyTavern-Horae](https://github.com/SenriYuki/SillyTavern-Horae) by SenriYuki.

## License

[Apache-2.0](LICENSE), Copyright 2026 CrystalCore Studio / Alisher Umarov. SillyTavern-Horae publishes no license of its own, so this grant does not extend to material derived from it.

## Contact

founder@taleengine.dev · support@taleengine.dev

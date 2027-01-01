# ObsidianSync

Personal Obsidian automation and sync toolkit built with Python. Provides modular local pipelines for vault maintenance, quality checks, reflection syncing, and optional Cloudflare Worker integration.

## Architecture

- **`bricks/`** — modular building blocks (AI gateway, audio/STT processing, auditing, domain routing, entity linking, deduplication, token optimization, vault hygiene).
- **`cloudflare_worker/`** — optional Cloudflare Worker (`worker.js`, `wrangler.toml`, `README_DEPLOY.md`) for buffering incoming messages/events via environment secrets.
- **`config/`** — non-sensitive JSON policies, templates, and allowlists.
- **Core entry points:**
  - `lego_core.py` — shared configuration loader, vault indexing, secret/PII redaction utilities.
  - `sync_reflection.py` — reflection sync pipeline with self-test support.
  - `pro_quality_gate.py` — quality gate and consistency checks.
  - `platform_concierge.py` — orchestration loop and command handling.
  - `make_handoff_pack.py` — sanitized snapshot/handoff pack generator.
  - `car_schema_probe.py` — schema probe and diagnostics utility.

## Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/boobemaerlygmail/ObsidianSync.git
   cd ObsidianSync

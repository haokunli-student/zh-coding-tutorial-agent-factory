# zh-coding-tutorial-agent-factory

[![CI](https://github.com/haokunli-student/zh-coding-tutorial-agent-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/haokunli-student/zh-coding-tutorial-agent-factory/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/tests-148%20automated-brightgreen.svg)](tests/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Agent-native Chinese coding tutorial factory derived from [`haokunli-student/zh-coding-tutorial-factory`](https://github.com/haokunli-student/zh-coding-tutorial-factory).

It separates **Agent orchestration & tool contracts** from **Remotion/React rendering** and **channel publishing adapters**, so LLM agents or MCP clients can plan episodes, validate safety/quality guards, render 1080p videos (with source-aware idempotency, process-group timeouts, and atomic staging), probe media before publishing, and gate publishing behind explicit human approval tokens.

## Architecture

```text
Topic / Brief
   │
   ▼
[plan_episode] ──▶ EpisodeConfig JSON
   │
   ▼
[validate_episode_schema] ──▶ contracts/episode.schema.json
   │
   ▼
[guard_content] ──▶ secrets / banned terms / length hygiene
   │
   ▼
[render_episode] ──▶ staged props + atomic <run_id>/video.mp4 (or *.failed)
   │
   ▼
[publish_channel] ──▶ dry_run_passed (appr_*) ──▶ human approval ──▶ approved_handoff
```

## Repository Layout

- `agent/mcp_server.py` — Zero-dependency stdio MCP (JSON-RPC 2.0) server exposing all 6 tools.
- `agent/orchestrator_skeleton.py` — Minimal Python CLI/orchestrator demonstrating dry-run planning and handoff payloads.
- `agent/content_guard_adapter.py` — Pure, side-effect-free content & secret guard used by `guard_content` and `render_episode`.
- `agent/render_runner.py` — Render runner supporting `placeholder` and `remotion` backends, idempotent caching, process-group timeouts, and atomic artifact promotion.
- `agent/publish_gate.py` — Dry-run validator, HMAC single-use expiring approval tokens, and human-in-the-loop handoff gate.
- `agent/media_probe.py` — Pre-publish media probe: MP4 container structure checks plus ffprobe stream/duration/resolution/audio validation (explicit degraded mode without ffprobe).
- `agent/placeholder_media.py` — Embedded real 2s placeholder MP4 so the placeholder backend produces probe-passing media.
- `agent/tools_manifest.json` — Declarative tool manifest aligned with `mcp_server.py`.
- `contracts/episode.schema.json` — JSON Schema for validating episode specs before rendering.
- `tests/` — **148 automated tests across 15 test suites** (`test_mcp_server.py` + `test_rsi_round1.py`–`test_rsi_round14.py`) covering JSON-RPC 2.0 protocol handling, schema validation, secret/PII/content guards, render cache/overwrite/timeout/probe, HMAC single-use approval gates, and cross-platform CI (Ubuntu & Windows, Python 3.10 & 3.12).
- `docs/MIGRATION_FROM_FACTORY.md` — Mapping guide from `zh-coding-tutorial-factory` into this repo.

## Quick Start

CLI dry-run:

```bash
python agent/orchestrator_skeleton.py --topic "Vectorized NumPy rolling returns" --dry-run
```

Run all **148 automated tests** (15 test suites):

```bash
python -m pytest -v
```

Stdio MCP Server (JSON-RPC 2.0, newline-delimited):

```bash
python agent/mcp_server.py
```

Example MCP client config:

```json
{
  "mcpServers": {
    "zh-coding-tutorial-factory": {
      "command": "python",
      "args": ["agent/mcp_server.py"]
    }
  }
}
```

## MCP Tools Reference & Examples

The stdio server exposes 6 tools:

1. `plan_episode` — Generate a structured episode plan and run self-validation.
2. `validate_episode_schema` — Validate an episode payload against `contracts/episode.schema.json`.
3. `guard_content` — Scan title, narrations, and code snippets for secrets, banned terms, and length limits.
4. `render_episode` — Run schema + guard pre-gates, stage `episode.props.json`, and execute `placeholder` or `remotion` rendering.
5. `publish_channel` — Dry-run media-probe/guard checks, issue a single-use expiring approval (token delivered via file), and enforce explicit human approval before handoff.
6. `get_publish_readback` — Read-only, token-redacted query over the publish audit ledger.

### End-to-End JSON-RPC 2.0 Examples

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}
{"jsonrpc":"2.0","id":2,"method":"notifications/initialized"}
{"jsonrpc":"2.0","id":3,"method":"tools/list"}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"plan_episode","arguments":{"topic":"NumPy 向量化滚动收益","aspect_ratio":"16:9"}}}
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"validate_episode_schema","arguments":{"episode":{"episode_id":"ep-numpy-rolling","title":"NumPy 向量化滚动收益","language":"zh-CN","sections":[{"id":"hook","narration":"开场对比向量化与循环","duration_sec":20}]}}}}
{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"guard_content","arguments":{"strict":false,"episode":{"episode_id":"ep-numpy-rolling","title":"NumPy 向量化滚动收益","language":"zh-CN","sections":[{"id":"hook","narration":"开场对比向量化与循环","duration_sec":20}]}}}}
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"render_episode","arguments":{"episode_id":"ep-numpy-rolling","episode_config_path":"/abs/path/to/episode.json","factory_root":"/abs/path/to/zh-coding-tutorial-factory","output_root":"artifacts/renders","aspect_ratio":"16:9","resolution":"1080p","fps":30,"backend":"placeholder","entry_point":"src/index.ts","composition_id":"TutorialEpisode","overwrite":false}}}
{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"publish_channel","arguments":{"episode_id":"ep-numpy-rolling","channel":"xiaohongshu","artifact_path":"/abs/path/to/artifacts/renders/ep-numpy-rolling/<run_id>/video.mp4","episode_config_path":"/abs/path/to/episode.json","dry_run":true}}}  → returns approval_id + token_file (token itself is not returned)
```

## Approval Token Lifecycle (`publish_channel`)

`publish_channel` never executes live browser automation or reads session cookies inside MCP. Human sign-off is bound to the exact artifact bytes and episode content via a single-use, expiring HMAC token (`appr_<32 hex>`):

1. **Dry-run & token issuance (`dry_run: true`)**
   - Validates `episode_id`, `channel` (`bilibili`, `weixin-channels`, `xiaohongshu`), the artifact via the media probe (size floor, MP4 container structure, and ffprobe codec/duration/resolution/audio checks when available; explicit `degraded` container-only mode otherwise), and the episode config via `guard_episode_content`. `episode_config_path` is required unless `allow_unguarded: true` is passed explicitly (audit-logged).
   - The token is **not returned to the caller by default**: the response carries `approval_id`, `approval_expires_at` (default TTL 30 min), and `token_file`, a `0600` file under `<audit_dir>/approvals/` for the human operator. `reveal_token: true` restores inline delivery for trusted local callers and is audit-logged.
   - Tokens are HMACs keyed by a server-side secret (env `ZH_TUTORIAL_APPROVAL_SECRET`, else a generated `0600` `.approval_secret` in the state dir), so knowing every input does not let a caller recompute one.
2. **Unapproved live call (`dry_run: false, approved: false`)** — blocked, `approval_required` (`APPROVAL_REQUIRED`).
3. **Token problems** — unknown/changed artifact or config: `approval_mismatch` (`APPROVAL_TOKEN_MISMATCH`); already spent: `approval_replayed` (`APPROVAL_TOKEN_REPLAYED`); past TTL: `approval_expired` (`APPROVAL_TOKEN_EXPIRED`). Re-run dry-run for a fresh approval. The token binds episode/channel/artifact SHA-256/episode payload, not the artifact path.
4. **Approved handoff (`dry_run: false, approved: true, approval_token: "<from token_file>"`)**
   - Consumes the token (single-use) and returns `status: "approved_handoff"` with `handoff.mode: "manual_or_external_adapter"` so an external runner or human operator can invoke the upstream publisher. The token value is never echoed in responses or written to the audit log.

### Breaking changes in 0.3.0 (RSI round 1)

- `dry_run` no longer returns `expected_approval_token` unless `reveal_token: true`; old deterministic tokens are invalid.
- `episode_config_path` is required for publish (or explicit `allow_unguarded: true`); its `episode_id` must match the publish `episode_id`.
- Fake/undersized/non-MP4 artifacts fail the media probe (placeholder renders now emit a real tiny MP4 and pass, with a placeholder warning).
- Render idempotency keys include a factory/agent source fingerprint, so the first render after upgrading (or after factory source changes) misses the old cache once.
- Dry-run renders land in `<run_id>.dryrun/` with their own retention quota (`keep_dry_run`) and never evict real renders.
- Render output is container-probed before promotion: a corrupt/undersized `video.mp4` fails as `RENDER_MEDIA_INVALID` instead of becoming `latest.json`/cache. The idempotency fingerprint covers the factory `src/` and `public/` trees (bounded), so scene-component edits bust the cache.
- `guard_content` also warns on possible personal data (CN mobile numbers, non-example emails); strict mode blocks on it. The pip wheel ships `agent/episode.schema.json`, so the installed `zh-tutorial-mcp` console script works without a repo checkout.

## License

MIT — see [LICENSE](LICENSE).

# zh-coding-tutorial-agent-factory

Agent-native Chinese coding tutorial factory derived from [`haokunli-student/zh-coding-tutorial-factory`](https://github.com/haokunli-student/zh-coding-tutorial-factory).

It separates **Agent orchestration & tool contracts** from **Remotion/React rendering** and **channel publishing adapters**, so LLM agents or MCP clients can plan episodes, validate safety/quality guards, render 1080p videos (with idempotency, process-group timeouts, and atomic staging), and gate publishing behind explicit human approval tokens.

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

- `agent/mcp_server.py` — Zero-dependency stdio MCP (JSON-RPC 2.0) server exposing all 5 tools.
- `agent/orchestrator_skeleton.py` — Minimal Python CLI/orchestrator demonstrating dry-run planning and handoff payloads.
- `agent/content_guard_adapter.py` — Pure, side-effect-free content & secret guard used by `guard_content` and `render_episode`.
- `agent/render_runner.py` — Render runner supporting `placeholder` and `remotion` backends, idempotent caching, process-group timeouts, and atomic artifact promotion.
- `agent/publish_gate.py` — Dry-run validator, deterministic approval token generator, and human-in-the-loop handoff gate.
- `agent/tools_manifest.json` — Declarative tool manifest aligned with `mcp_server.py`.
- `contracts/episode.schema.json` — JSON Schema for validating episode specs before rendering.
- `tests/test_mcp_server.py` — Unit tests covering protocol handling, schema validation, guard gates, render cache/overwrite/timeout archival, and publish approval gates.
- `docs/MIGRATION_FROM_FACTORY.md` — Mapping guide from `zh-coding-tutorial-factory` into this repo.

## Quick Start

CLI dry-run:

```bash
python agent/orchestrator_skeleton.py --topic "Vectorized NumPy rolling returns" --dry-run
```

Run unit tests:

```bash
pytest -v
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

The stdio server exposes 5 tools:

1. `plan_episode` — Generate a structured episode plan and run self-validation.
2. `validate_episode_schema` — Validate an episode payload against `contracts/episode.schema.json`.
3. `guard_content` — Scan title, narrations, and code snippets for secrets, banned terms, and length limits.
4. `render_episode` — Run schema + guard pre-gates, stage `episode.props.json`, and execute `placeholder` or `remotion` rendering.
5. `publish_channel` — Dry-run artifact/guard checks, issue an `expected_approval_token`, and enforce explicit human approval before handoff.

### End-to-End JSON-RPC 2.0 Examples

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}
{"jsonrpc":"2.0","id":2,"method":"notifications/initialized"}
{"jsonrpc":"2.0","id":3,"method":"tools/list"}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"plan_episode","arguments":{"topic":"NumPy 向量化滚动收益","aspect_ratio":"16:9"}}}
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"validate_episode_schema","arguments":{"episode":{"episode_id":"ep-numpy-rolling","title":"NumPy 向量化滚动收益","language":"zh-CN","sections":[{"id":"hook","narration":"开场对比向量化与循环","duration_sec":20}]}}}}
{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"guard_content","arguments":{"strict":false,"episode":{"episode_id":"ep-numpy-rolling","title":"NumPy 向量化滚动收益","language":"zh-CN","sections":[{"id":"hook","narration":"开场对比向量化与循环","duration_sec":20}]}}}}
{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"render_episode","arguments":{"episode_id":"ep-numpy-rolling","episode_config_path":"/abs/path/to/episode.json","factory_root":"/abs/path/to/zh-coding-tutorial-factory","output_root":"artifacts/renders","aspect_ratio":"16:9","resolution":"1080p","fps":30,"backend":"placeholder","entry_point":"src/index.ts","composition_id":"TutorialEpisode","overwrite":false}}}
{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"publish_channel","arguments":{"episode_id":"ep-numpy-rolling","channel":"xiaohongshu","artifact_path":"/abs/path/to/artifacts/renders/ep-numpy-rolling/<run_id>/video.mp4","episode_config_path":"/abs/path/to/episode.json","dry_run":true}}}
```

## Approval Token Lifecycle (`publish_channel`)

`publish_channel` never executes live browser automation or reads session cookies inside MCP. Instead, it binds human sign-off to the exact artifact and content via a deterministic token (`appr_<16 hex>`):

1. **Dry-run & token issuance (`dry_run: true`)**
   - Validates `episode_id`, `channel` (`bilibili`, `weixin-channels`, `xiaohongshu`), non-empty `artifact_path`, and optional `episode_config_path` (via `guard_episode_content`).
   - Computes `expected_approval_token` from `episode_id`, `channel`, resolved `artifact_path`, `artifact_sha256`, and normalized `episode` payload.
   - Returns `status: "dry_run_passed"`.
2. **Unapproved live call (`dry_run: false, approved: false`)**
   - Blocked with `isError: true`, `status: "approval_required"`, and `error.code: "APPROVAL_REQUIRED"`.
3. **Token mismatch (`dry_run: false, approved: true, approval_token: "..."`)**
   - If the artifact bytes, path, or episode config changed after review, the token no longer matches; blocked with `status: "approval_mismatch"` (`APPROVAL_TOKEN_MISMATCH`).
4. **Approved handoff (`dry_run: false, approved: true, approval_token: "<expected_approval_token>"`)**
   - Returns `status: "approved_handoff"` with `handoff.mode: "manual_or_external_adapter"` so an external runner or human operator can invoke the upstream publisher (`tools/weixin-channels/web_publisher.py`, `tools/xiaohongshu/web_publisher.py`, or `scripts/channels_ops.py`).

## License

MIT — see [LICENSE](LICENSE).

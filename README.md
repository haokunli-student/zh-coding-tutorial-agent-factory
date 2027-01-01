# zh-coding-tutorial-agent-factory

Agent-native Chinese coding tutorial factory derived from [`haokunli-student/zh-coding-tutorial-factory`](https://github.com/haokunli-student/zh-coding-tutorial-factory).

It separates **Agent orchestration & tool contracts** from **Remotion/React rendering** and **channel publishing adapters**, so LLM agents or MCP clients can plan episodes, validate safety/quality guards, render 1080p videos, and publish with explicit human-in-the-loop gates.

## Architecture

```text
Topic / Brief
   │
   ▼
[Planner Agent] ──▶ episode.config.json (validated schema)
   │
   ▼
[Guard & QA Tool] ──▶ content_guard.py / readback checks
   │
   ▼
[Render Tool] ──▶ Remotion / React pipeline (from zh-coding-tutorial-factory)
   │
   ├──▶ [WeChat Channels Adapter] (draft / publish gate)
   └──▶ [Xiaohongshu Adapter] (batch assets / publish gate)
```

## Repository Layout

- `agent/mcp_server.py` — Zero-dependency stdio MCP (JSON-RPC 2.0) server exposing `plan_episode` and `validate_episode_schema`.
- `agent/tools_manifest.json` — Declarative tool definitions (`plan_episode`, `guard_content`, `render_episode`, `publish_channel`) ready for MCP/Function Calling wrapping.
- `agent/orchestrator_skeleton.py` — Minimal Python CLI/orchestrator demonstrating dry-run planning, guard checks, and deterministic handoff to existing scripts.
- `contracts/episode.schema.json` — JSON Schema for validating episode specs before rendering.
- `docs/MIGRATION_FROM_FACTORY.md` — Mapping guide from `zh-coding-tutorial-factory` (`GEMINI_PROMPT.md`, `episode.config.json`, `tools/weixin-channels/`, `tools/xiaohongshu/`) into this repo.

## Quick Start

CLI dry-run:

```bash
python agent/orchestrator_skeleton.py --topic "Vectorized NumPy rolling returns" --dry-run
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

## License

MIT — see [LICENSE](LICENSE).

"""RSI round 9: render filesystem errors must not escape call_tool, episode
config size cap on the render path (publish already had one), UTF-8 BOM on
the first stdio line from Windows MCP clients."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import mcp_server  # noqa: E402
import publish_gate  # noqa: E402
from render_runner import RenderRequest, run_render_episode  # noqa: E402


def _factory(tmp_path: Path) -> Path:
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    (factory / "package.json").write_text('{"name":"f"}', encoding="utf-8")
    return factory


def _config(tmp_path: Path, extra: dict | None = None) -> tuple[Path, str]:
    plan = mcp_server.call_tool(
        "plan_episode", {"topic": "NumPy 滚动收益"})["structuredContent"]["episode"]
    if extra:
        plan.update(extra)
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    return cfg, plan["episode_id"]


def _render_args(tmp_path: Path, cfg: Path, ep_id: str) -> dict:
    return {
        "episode_id": ep_id,
        "episode_config_path": str(cfg),
        "factory_root": str(_factory(tmp_path)),
        "output_root": str(tmp_path / "out"),
        "backend": "placeholder",
    }


def test_render_output_root_under_file_is_structured_error(tmp_path):
    cfg, ep_id = _config(tmp_path)
    blocker = tmp_path / "afile"
    blocker.write_text("x", encoding="utf-8")
    args = _render_args(tmp_path, cfg, ep_id)
    args["output_root"] = str(blocker / "sub")
    result = mcp_server.call_tool("render_episode", args)  # must not raise
    assert result["isError"] is True
    assert result["structuredContent"]["status"] == "failed"
    assert result["structuredContent"]["error"]["code"] == "RENDER_SETUP_ERROR"


def test_render_oversized_config_rejected(tmp_path):
    cfg, ep_id = _config(
        tmp_path, extra={"blob": "x" * (publish_gate.MAX_EPISODE_CONFIG_BYTES + 1)})
    result = mcp_server.call_tool(
        "render_episode", _render_args(tmp_path, cfg, ep_id))
    assert result["isError"] is True
    assert "too large" in result["content"][0]["text"]


def test_runner_oversized_config_structured_failure(tmp_path):
    cfg, ep_id = _config(
        tmp_path, extra={"blob": "x" * (publish_gate.MAX_EPISODE_CONFIG_BYTES + 1)})
    result = run_render_episode(RenderRequest(
        episode_id=ep_id, episode_config_path=cfg,
        factory_root=_factory(tmp_path), output_root=tmp_path / "out"))
    assert result["status"] == "failed"
    assert result["error"]["code"] == "EPISODE_CONFIG_TOO_LARGE"


def test_stdio_bom_first_line_accepted():
    payload = b'\xef\xbb\xbf{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
    inp = io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")
    out = io.StringIO()
    mcp_server.serve_stdio(inp, out)
    response = json.loads(out.getvalue())
    assert response["id"] == 1
    assert response["result"] == {}

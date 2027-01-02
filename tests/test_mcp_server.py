"""Unit tests for agent/mcp_server.py and contracts/episode.schema.json."""

from __future__ import annotations

import io
import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENT_DIR = REPO_ROOT / "agent"
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import mcp_server  # noqa: E402
import props_adapter  # noqa: E402
import render_runner  # noqa: E402


def test_schema_file_is_valid_json_and_has_expected_contract() -> None:
    schema = mcp_server.load_episode_schema()
    assert schema["title"] == "EpisodeConfig"
    assert set(schema["required"]) == {"episode_id", "title", "language", "sections"}
    assert schema["properties"]["aspect_ratio"]["enum"] == ["16:9", "9:16", "3:4"]
    assert set(schema["properties"]["publish_targets"]["items"]["enum"]) == {
        "bilibili",
        "weixin-channels",
        "xiaohongshu",
    }


def test_validate_episode_payload_valid_and_invalid() -> None:
    valid_episode = {
        "episode_id": "ep-numpy-rolling",
        "title": "Vectorized NumPy rolling returns",
        "language": "zh-CN",
        "aspect_ratio": "16:9",
        "publish_targets": ["bilibili", "xiaohongshu"],
        "sections": [
            {"id": "hook", "narration": "Intro", "duration_sec": 15},
        ],
    }
    assert mcp_server.validate_episode_payload(valid_episode) == []

    invalid_episode = {
        "episode_id": "",
        "title": "Bad",
        "aspect_ratio": "4:3",
        "publish_targets": ["unknown-platform"],
        "sections": [
            {"id": "hook", "narration": "", "duration_sec": 0},
        ],
    }
    errors = mcp_server.validate_episode_payload(invalid_episode)
    assert any("missing required field: language" in err for err in errors)
    assert any("episode_id" in err for err in errors)
    assert any("aspect_ratio" in err for err in errors)
    assert any("publish_targets[0]" in err for err in errors)
    assert any("sections[0].narration" in err for err in errors)
    assert any("sections[0].duration_sec" in err for err in errors)


def test_stdio_initialize_tools_list_and_call_plan_and_validate() -> None:
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "plan_episode",
                "arguments": {"topic": "NumPy 向量化滚动收益", "aspect_ratio": "16:9"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "validate_episode_schema",
                "arguments": {
                    "episode": {
                        "episode_id": "ep-1",
                        "title": "Test",
                        "language": "zh-CN",
                        "sections": [{"id": "s1", "narration": "Hello"}],
                    }
                },
            },
        },
    ]
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()

    mcp_server.serve_stdio(input_stream=stdin, output_stream=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(lines) == 4  # notifications/initialized produces no response

    init_resp = lines[0]
    assert init_resp["id"] == 1
    assert init_resp["result"]["serverInfo"]["name"] == "zh-coding-tutorial-agent-factory"

    tools_resp = lines[1]
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert tool_names == {
        "plan_episode",
        "validate_episode_schema",
        "guard_content",
        "render_episode",
        "publish_channel",
        "get_publish_readback",
    }

    plan_resp = lines[2]
    plan_payload = plan_resp["result"]["structuredContent"]
    assert plan_payload["valid"] is True
    assert plan_payload["schema_errors"] == []
    assert plan_payload["episode"]["title"] == "NumPy 向量化滚动收益"
    assert mcp_server.EPISODE_ID_PATTERN.match(plan_payload["episode"]["episode_id"])

    validate_resp = lines[3]
    assert validate_resp["result"]["structuredContent"] == {"valid": True, "errors": []}


def test_stdio_error_handling() -> None:
    stdin = io.StringIO(
        "\n".join(
            [
                "{not-valid-json",
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "unknown/method"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {"name": "plan_episode", "arguments": {"topic": ""}},
                    }
                ),
            ]
        )
        + "\n"
    )
    stdout = io.StringIO()

    mcp_server.serve_stdio(input_stream=stdin, output_stream=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["error"]["code"] == -32601
    assert lines[2]["result"]["isError"] is True


def test_render_episode_validation_and_cache_branches() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        factory_root = tmp_path / "factory"
        factory_root.mkdir()
        output_root = tmp_path / "artifacts"

        bad_id = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "BAD ID!",
                "episode_config_path": str(tmp_path / "ep.json"),
                "factory_root": str(factory_root),
            },
        )
        assert bad_id["isError"] is True

        invalid_cfg_path = tmp_path / "invalid_ep.json"
        invalid_cfg_path.write_text(json.dumps({"title": "Missing required fields"}), encoding="utf-8")
        bad_schema = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-invalid",
                "episode_config_path": str(invalid_cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
            },
        )
        assert bad_schema["isError"] is True
        assert bad_schema["structuredContent"]["status"] == "validation_failed"
        assert bad_schema["structuredContent"]["error"]["code"] == "SCHEMA_VALIDATION_FAILED"

        valid_cfg_path = tmp_path / "valid_ep.json"
        valid_cfg = {
            "episode_id": "ep-numpy-rolling",
            "title": "Vectorized NumPy rolling returns",
            "language": "zh-CN",
            "aspect_ratio": "16:9",
            "sections": [{"id": "hook", "narration": "Intro", "duration_sec": 10}],
        }
        valid_cfg_path.write_text(json.dumps(valid_cfg), encoding="utf-8")

        base_args = {
            "episode_id": "ep-numpy-rolling",
            "episode_config_path": str(valid_cfg_path),
            "factory_root": str(factory_root),
            "output_root": str(output_root),
            "overwrite": False,
        }
        first = mcp_server.call_tool("render_episode", base_args)
        assert first.get("isError") is not True
        first_sc = first["structuredContent"]
        assert first_sc["status"] == "succeeded"
        assert Path(first_sc["artifacts"]["video_path"]).is_file()

        second = mcp_server.call_tool("render_episode", base_args)
        assert second.get("isError") is not True
        second_sc = second["structuredContent"]
        assert second_sc["status"] == "cached"
        assert second_sc["idempotency_key"] == first_sc["idempotency_key"]
        assert second_sc["run_id"] == first_sc["run_id"]


def test_render_retention_props_adapter_and_cover_artifact(monkeypatch) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        factory_root = tmp_path / "factory"
        (factory_root / "src").mkdir(parents=True)
        (factory_root / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
        output_root = tmp_path / "artifacts"

        cfg_path = tmp_path / "ep.json"
        cfg = {
            "episode_id": "ep-retention",
            "title": "Retention test",
            "language": "zh-CN",
            "aspect_ratio": "16:9",
            "sections": [{"id": "hook", "narration": "Intro", "duration_sec": 10}],
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        assert props_adapter.validate_factory_entrypoint(factory_root, "src/index.ts") == []
        assert len(props_adapter.validate_factory_entrypoint(factory_root, "src/missing.ts")) == 1

        def _with_cover_cmd(_req: render_runner.RenderRequest, stage_dir: Path, props_path=None) -> list[str]:
            assert props_path is not None and props_path.is_file()
            props_data = json.loads(props_path.read_text(encoding="utf-8"))
            assert props_data["episodeId"] == "ep-retention"
            return [
                sys.executable,
                "-c",
                (
                    "import pathlib, sys; "
                    f"sys.path.insert(0, {str(AGENT_DIR)!r}); "
                    "from placeholder_media import placeholder_mp4_bytes; "
                    "out = pathlib.Path(sys.argv[1]); "
                    "(out / 'video.mp4').write_bytes(placeholder_mp4_bytes()); "
                    "(out / 'cover.png').write_bytes(b'PNG')"
                ),
                str(stage_dir),
            ]

        monkeypatch.setattr(render_runner, "build_render_command", _with_cover_cmd)

        run_ids: list[str] = []
        for idx in range(4):
            cfg["sections"][0]["duration_sec"] = 10 + idx
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            res = mcp_server.call_tool(
                "render_episode",
                {
                    "episode_id": "ep-retention",
                    "episode_config_path": str(cfg_path),
                    "factory_root": str(factory_root),
                    "output_root": str(output_root),
                    "require_entrypoint": True,
                    "keep_succeeded": 2,
                    "keep_failed": 1,
                },
            )
            assert res.get("isError") is not True
            sc = res["structuredContent"]
            assert "cover_path" in sc["artifacts"]
            assert sc["metrics"]["cover_bytes"] == 3
            run_ids.append(sc["run_id"])

        ep_dir = output_root / "ep-retention"
        ok_dirs = sorted(p.name for p in ep_dir.iterdir() if p.is_dir() and not p.name.endswith(".failed") and not p.name.startswith("."))
        assert len(ok_dirs) == 2
        assert ok_dirs[-1] == run_ids[-1]


def test_publish_channel_dry_run_approval_and_readback() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        from placeholder_media import placeholder_mp4_bytes
        video_path = tmp_path / "video.mp4"
        video_path.write_bytes(placeholder_mp4_bytes())
        audit_log = tmp_path / "publish_audit.jsonl"

        cfg_path = tmp_path / "episode.json"
        cfg_payload = {
            "episode_id": "ep-pub-1",
            "title": "Clean NumPy Tutorial",
            "language": "zh-CN",
            "sections": [{"id": "s1", "narration": "Walkthrough"}],
        }
        cfg_path.write_text(json.dumps(cfg_payload), encoding="utf-8")

        dry = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "audit_log_path": str(audit_log),
                "dry_run": True,
                "reveal_token": True,
            },
        )
        assert dry.get("isError") is not True
        token = dry["structuredContent"]["expected_approval_token"]

        unapproved = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "audit_log_path": str(audit_log),
                "dry_run": False,
                "approved": False,
            },
        )
        assert unapproved["isError"] is True

        approved = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "audit_log_path": str(audit_log),
                "dry_run": False,
                "approved": True,
                "approval_token": token,
            },
        )
        assert approved.get("isError") is not True
        assert approved["structuredContent"]["status"] == "approved_handoff"

        readback = mcp_server.call_tool(
            "get_publish_readback",
            {"episode_id": "ep-pub-1", "channel": "xiaohongshu", "audit_log_path": str(audit_log)},
        )
        assert readback.get("isError") is not True
        assert readback["structuredContent"]["count"] == 3


def test_stale_lock_reclaimed_and_entrypoint_traversal_blocked(tmp_path) -> None:
    ep_dir = tmp_path / "ep-x"; ep_dir.mkdir()
    (ep_dir / ".render.lock").write_text("999999999", encoding="ascii")  # dead pid
    with render_runner._episode_lock(ep_dir, timeout_sec=2.0):
        pass
    assert props_adapter.validate_factory_entrypoint(tmp_path, "../outside.ts")


def test_publish_token_not_leaked_on_mismatch(tmp_path) -> None:
    import publish_gate
    from placeholder_media import placeholder_mp4_bytes
    art = tmp_path / "v.mp4"; art.write_bytes(placeholder_mp4_bytes())
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps({"episode_id": "ep-x", "title": "t", "language": "zh-CN",
                               "sections": [{"id": "s", "narration": "中文旁白"}]}), encoding="utf-8")
    r = publish_gate.evaluate_publish_request(episode_id="ep-x", channel="bilibili",
        artifact_path_raw=str(art), episode_config_path_raw=str(cfg),
        dry_run=False, approved=True, approval_token="wrong",
        audit_log_path=tmp_path / "a.jsonl")
    assert r["status"] == "approval_mismatch" and "expected_approval_token" not in r
    assert "appr_" not in (tmp_path / "a.jsonl").read_text(encoding="utf-8")

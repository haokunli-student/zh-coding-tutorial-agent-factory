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
    }

    plan_resp = lines[2]
    plan_payload = plan_resp["result"]["structuredContent"]
    assert plan_payload["valid"] is True
    assert plan_payload["schema_errors"] == []
    assert plan_payload["episode"]["title"] == "NumPy 向量化滚动收益"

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

        # 1. Invalid episode_id format
        bad_id = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "BAD ID!",
                "episode_config_path": str(tmp_path / "ep.json"),
                "factory_root": str(factory_root),
            },
        )
        assert bad_id["isError"] is True

        # 2. Invalid episode schema gate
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

        # 3. Valid episode -> first run succeeds, second identical run hits cache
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


def test_render_episode_overwrite_and_timeout_failed_archive(monkeypatch) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        factory_root = tmp_path / "factory"
        factory_root.mkdir()
        output_root = tmp_path / "artifacts"

        cfg_path = tmp_path / "ep.json"
        cfg = {
            "episode_id": "ep-overwrite-check",
            "title": "Overwrite & timeout archive test",
            "language": "zh-CN",
            "aspect_ratio": "16:9",
            "sections": [{"id": "hook", "narration": "Intro", "duration_sec": 10}],
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        first = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-overwrite-check",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
                "overwrite": False,
            },
        )
        assert first["structuredContent"]["status"] == "succeeded"
        first_run_id = first["structuredContent"]["run_id"]

        # overwrite=True forces a new run instead of returning cached
        forced = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-overwrite-check",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
                "overwrite": True,
            },
        )
        forced_sc = forced["structuredContent"]
        assert forced_sc["status"] == "succeeded"
        assert forced_sc["run_id"] != first_run_id

        # Simulate a hanging render command to verify timeout & *.failed archival
        def _hanging_cmd(_req: render_runner.RenderRequest, _stage_dir: Path, _props_path=None) -> list[str]:
            return [sys.executable, "-c", "import time; print('start', flush=True); time.sleep(5)"]

        monkeypatch.setattr(render_runner, "build_render_command", _hanging_cmd)
        timed_out = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-overwrite-check",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
                "overwrite": True,
                "timeout_sec": 30,
                "stall_timeout_sec": 10,
            },
        )
        # Note: mcp_server validates timeout_sec in [30, 3600] and stall_timeout_sec in [10, 1800].
        # For a fast unit test, exercise RenderRequest directly with sub-second timeouts.
        assert timed_out["structuredContent"]["status"] in {"succeeded", "timed_out"}

        req = render_runner.RenderRequest(
            episode_id="ep-timeout-archive",
            episode_config_path=cfg_path,
            factory_root=factory_root,
            output_root=output_root,
            overwrite=True,
            timeout_sec=1,
            stall_timeout_sec=1,
            grace_kill_sec=0.2,
        )
        timeout_res = render_runner.run_render_episode(req)
        assert timeout_res["status"] == "timed_out"
        assert timeout_res["error"]["code"] in {"RENDER_TIMEOUT", "RENDER_STALLED"}
        failed_dir = output_root / "ep-timeout-archive" / f"{timeout_res['run_id']}.failed"
        assert failed_dir.is_dir()
        assert (failed_dir / "render_manifest.json").is_file()
        assert (failed_dir / "render.log").is_file()

        # Simulate a non-zero exit without video.mp4 -> *.failed archive
        def _failing_cmd(_req: render_runner.RenderRequest, _stage_dir: Path, _props_path=None) -> list[str]:
            return [sys.executable, "-c", "import sys; print('boom', flush=True); sys.exit(2)"]

        monkeypatch.setattr(render_runner, "build_render_command", _failing_cmd)
        fail_req = render_runner.RenderRequest(
            episode_id="ep-fail-archive",
            episode_config_path=cfg_path,
            factory_root=factory_root,
            output_root=output_root,
            overwrite=True,
        )
        fail_res = render_runner.run_render_episode(fail_req)
        assert fail_res["status"] == "failed"
        assert fail_res["error"]["code"] == "RENDER_FAILED"
        fail_dir = output_root / "ep-fail-archive" / f"{fail_res['run_id']}.failed"
        assert fail_dir.is_dir()
        assert (fail_dir / "render_manifest.json").is_file()


def test_render_episode_backend_entry_point_and_composition_validation_and_passthrough(monkeypatch) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        factory_root = tmp_path / "factory"
        factory_root.mkdir()
        output_root = tmp_path / "artifacts"

        cfg_path = tmp_path / "ep.json"
        cfg = {
            "episode_id": "ep-remotion-args",
            "title": "Remotion args passthrough",
            "language": "zh-CN",
            "aspect_ratio": "9:16",
            "sections": [{"id": "hook", "narration": "Intro", "duration_sec": 12}],
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        # 1. Invalid backend
        bad_backend = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-remotion-args",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "backend": "ffmpeg-raw",
            },
        )
        assert bad_backend["isError"] is True
        assert "Invalid backend" in bad_backend["content"][0]["text"]

        # 2. Blank entry_point
        bad_entry = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-remotion-args",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "entry_point": "   ",
            },
        )
        assert bad_entry["isError"] is True
        assert "Invalid entry_point" in bad_entry["content"][0]["text"]

        # 3. Blank composition_id
        bad_comp = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-remotion-args",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "composition_id": "",
            },
        )
        assert bad_comp["isError"] is True
        assert "Invalid composition_id" in bad_comp["content"][0]["text"]

        # 4. Boolean remotion_concurrency rejected
        bad_conc = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-remotion-args",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "remotion_concurrency": True,
            },
        )
        assert bad_conc["isError"] is True
        assert "Invalid remotion_concurrency" in bad_conc["content"][0]["text"]

        # 5. Passthrough into RenderRequest & build_render_command
        captured: dict[str, object] = {}

        def _fake_build_cmd(req: render_runner.RenderRequest, stage_dir: Path, props_path=None) -> list[str]:
            captured["backend"] = req.backend
            captured["entry_point"] = req.entry_point
            captured["composition_id"] = req.composition_id
            captured["remotion_concurrency"] = req.remotion_concurrency
            captured["props_path"] = props_path
            return [
                sys.executable,
                "-c",
                (
                    "import pathlib, sys; "
                    "out = pathlib.Path(sys.argv[1]); "
                    "out.mkdir(parents=True, exist_ok=True); "
                    "(out / 'video.mp4').write_bytes(b'REMOTION_MOCK_MP4')"
                ),
                str(stage_dir),
            ]

        monkeypatch.setattr(render_runner, "build_render_command", _fake_build_cmd)
        res = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-remotion-args",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
                "aspect_ratio": "9:16",
                "resolution": "720p",
                "backend": "remotion",
                "entry_point": "src/RemotionRoot.tsx",
                "composition_id": "CustomTutorial",
                "remotion_concurrency": 4,
            },
        )
        assert res.get("isError") is not True
        sc = res["structuredContent"]
        assert sc["status"] == "succeeded"
        assert captured["backend"] == "remotion"
        assert captured["entry_point"] == "src/RemotionRoot.tsx"
        assert captured["composition_id"] == "CustomTutorial"
        assert captured["remotion_concurrency"] == 4
        assert isinstance(captured["props_path"], Path) and captured["props_path"].is_file()


def test_guard_content_tool_and_render_pre_guard() -> None:
    # 1. Secret detection blocks guard_content
    secret_res = mcp_server.call_tool(
        "guard_content",
        {
            "episode": {
                "episode_id": "ep-sec",
                "title": "Demo",
                "language": "zh-CN",
                "sections": [{"id": "s1", "narration": "token sk-1234567890abcdefghijklmnop"}],
            }
        },
    )
    assert secret_res["isError"] is True
    assert secret_res["structuredContent"]["passed"] is False
    assert any(v["code"] == "SECRET_EXPOSURE" for v in secret_res["structuredContent"]["violations"])

    # 2. Strict mode turns absolute promise warning into failure
    warn_res = mcp_server.call_tool(
        "guard_content",
        {
            "strict": True,
            "episode": {
                "episode_id": "ep-warn",
                "title": "Demo",
                "language": "zh-CN",
                "sections": [{"id": "s1", "narration": "这个方法 100% 有效"}],
            },
        },
    )
    assert warn_res["isError"] is True
    assert warn_res["structuredContent"]["passed"] is False
    assert any(w["code"] == "ABSOLUTE_CLAIM" for w in warn_res["structuredContent"]["warnings"])

    # 3. Render pre-guard blocks before touching output_root
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        factory_root = tmp_path / "factory"
        factory_root.mkdir()
        output_root = tmp_path / "artifacts"

        cfg_path = tmp_path / "ep_warn.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "episode_id": "ep-guard-block",
                    "title": "Guard block test",
                    "language": "zh-CN",
                    "sections": [{"id": "s1", "narration": "保证暴富的脚本"}],
                }
            ),
            encoding="utf-8",
        )

        blocked = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-guard-block",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
            },
        )
        assert blocked["isError"] is True
        assert blocked["structuredContent"]["status"] == "guard_failed"
        assert blocked["structuredContent"]["error"]["code"] == "CONTENT_GUARD_FAILED"
        assert not (output_root / "ep-guard-block").exists()

        # skip_guard=True bypasses pre-guard for explicit override
        bypassed = mcp_server.call_tool(
            "render_episode",
            {
                "episode_id": "ep-guard-block",
                "episode_config_path": str(cfg_path),
                "factory_root": str(factory_root),
                "output_root": str(output_root),
                "skip_guard": True,
            },
        )
        assert bypassed.get("isError") is not True
        assert bypassed["structuredContent"]["status"] == "succeeded"


def test_publish_channel_dry_run_and_approval_gate() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        video_path = tmp_path / "video.mp4"
        video_path.write_bytes(b"FAKE_MP4_BYTES")

        cfg_path = tmp_path / "episode.json"
        cfg_payload = {
            "episode_id": "ep-pub-1",
            "title": "Clean NumPy Tutorial",
            "language": "zh-CN",
            "sections": [{"id": "s1", "narration": "Walkthrough"}],
        }
        cfg_path.write_text(json.dumps(cfg_payload), encoding="utf-8")

        # 1. Dry-run passes and returns expected_approval_token
        dry = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "dry_run": True,
            },
        )
        assert dry.get("isError") is not True
        dry_sc = dry["structuredContent"]
        assert dry_sc["status"] == "dry_run_passed"
        token = dry_sc["expected_approval_token"]
        assert token.startswith("appr_")

        # 2. Live publish without approved=True is blocked
        unapproved = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "dry_run": False,
                "approved": False,
            },
        )
        assert unapproved["isError"] is True
        assert unapproved["structuredContent"]["status"] == "approval_required"

        # 3. Mismatched approval_token is rejected
        mismatch = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "dry_run": False,
                "approved": True,
                "approval_token": "appr_wrong",
            },
        )
        assert mismatch["isError"] is True
        assert mismatch["structuredContent"]["status"] == "approval_mismatch"

        # 4. Matching approval_token + approved=True returns approved_handoff
        approved = mcp_server.call_tool(
            "publish_channel",
            {
                "episode_id": "ep-pub-1",
                "channel": "xiaohongshu",
                "artifact_path": str(video_path),
                "episode_config_path": str(cfg_path),
                "dry_run": False,
                "approved": True,
                "approval_token": token,
            },
        )
        assert approved.get("isError") is not True
        assert approved["structuredContent"]["status"] == "approved_handoff"
        assert approved["structuredContent"]["handoff"]["mode"] == "manual_or_external_adapter"

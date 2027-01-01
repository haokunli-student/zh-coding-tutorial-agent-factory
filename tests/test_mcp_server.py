"""Unit and contract tests for agent/mcp_server.py and contracts/episode.schema.json."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

import mcp_server
from orchestrator_skeleton import build_episode_plan

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / "contracts" / "episode.schema.json"
SERVER_SCRIPT = REPO_ROOT / "agent" / "mcp_server.py"


def _valid_episode(**overrides: Any) -> dict[str, Any]:
    episode = build_episode_plan(topic="NumPy 向量化滚动收益率", aspect_ratio="16:9")
    episode.update(overrides)
    return episode


class TestEpisodeSchemaContract:
    def test_schema_file_is_valid_draft_2020_12(self) -> None:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        assert schema["title"] == "EpisodeConfig"
        assert schema["type"] == "object"
        assert schema["required"] == ["episode_id", "title", "language", "sections"]

    def test_load_episode_schema_matches_contract_file(self) -> None:
        expected = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        assert mcp_server.load_episode_schema() == expected

    @pytest.mark.parametrize("aspect_ratio", ["16:9", "9:16", "3:4"])
    def test_generated_plan_passes_jsonschema_and_builtin_validator(self, aspect_ratio: str) -> None:
        schema = mcp_server.load_episode_schema()
        plan = build_episode_plan(topic="Python 列表推导式", aspect_ratio=aspect_ratio)
        Draft202012Validator(schema).validate(plan)
        assert mcp_server.validate_episode_payload(plan, schema) == []


class TestValidateEpisodePayload:
    def test_non_dict_payload_rejected(self) -> None:
        errors = mcp_server.validate_episode_payload(["not", "a", "dict"])
        assert errors == ["episode must be a JSON object"]

    def test_missing_required_fields_reported(self) -> None:
        errors = mcp_server.validate_episode_payload({})
        for field in ("episode_id", "title", "language", "sections"):
            assert f"missing required field: {field}" in errors

    def test_empty_strings_and_bad_types_rejected(self) -> None:
        payload = _valid_episode(
            episode_id="   ",
            title="",
            language=123,
            aspect_ratio="4:3",
            publish_targets=["bilibili", "unknown-platform"],
        )
        errors = mcp_server.validate_episode_payload(payload)
        assert "episode_id must be a non-empty string" in errors
        assert "title must be a non-empty string" in errors
        assert "language must be a string" in errors
        assert any("aspect_ratio must be one of" in err for err in errors)
        assert any("publish_targets[1] must be one of" in err for err in errors)

    def test_publish_targets_must_be_list(self) -> None:
        errors = mcp_server.validate_episode_payload(_valid_episode(publish_targets="bilibili"))
        assert "publish_targets must be a list" in errors

    def test_empty_sections_rejected(self) -> None:
        errors = mcp_server.validate_episode_payload(_valid_episode(sections=[]))
        assert "sections must be a non-empty list" in errors

    def test_invalid_section_entries_rejected(self) -> None:
        payload = _valid_episode(
            sections=[
                "not-an-object",
                {"id": "", "narration": "  ", "code_snippet": 42, "duration_sec": True},
                {"id": "s3", "narration": "ok", "duration_sec": 0},
            ]
        )
        errors = mcp_server.validate_episode_payload(payload)
        assert "sections[0] must be an object" in errors
        assert "sections[1].id must be a non-empty string" in errors
        assert "sections[1].narration must be a non-empty string" in errors
        assert "sections[1].code_snippet must be a string" in errors
        assert "sections[1].duration_sec must be a number >= 1" in errors
        assert "sections[2].duration_sec must be a number >= 1" in errors


class TestToolsAndJsonRpc:
    def test_tool_definitions_embed_episode_schema(self) -> None:
        tools = {tool["name"]: tool for tool in mcp_server.tool_definitions()}
        assert set(tools) == {"plan_episode", "validate_episode_schema"}
        assert tools["validate_episode_schema"]["inputSchema"]["properties"]["episode"] == mcp_server.load_episode_schema()

    def test_call_tool_plan_episode_valid_and_invalid(self) -> None:
        ok = mcp_server.call_tool("plan_episode", {"topic": "Pandas groupby", "aspect_ratio": "9:16"})
        assert "isError" not in ok
        assert ok["structuredContent"]["valid"] is True
        assert ok["structuredContent"]["schema_errors"] == []
        assert ok["structuredContent"]["episode"]["aspect_ratio"] == "9:16"
        assert json.loads(ok["content"][0]["text"]) == ok["structuredContent"]

        bad_topic = mcp_server.call_tool("plan_episode", {"topic": "   "})
        assert bad_topic["isError"] is True

        bad_ratio = mcp_server.call_tool("plan_episode", {"topic": "Demo", "aspect_ratio": "1:1"})
        assert bad_ratio["isError"] is True

    def test_call_tool_validate_episode_schema_and_unknown_tool(self) -> None:
        valid_res = mcp_server.call_tool("validate_episode_schema", {"episode": _valid_episode()})
        assert valid_res["structuredContent"] == {"valid": True, "errors": []}

        invalid_res = mcp_server.call_tool("validate_episode_schema", {"episode": {"episode_id": "only-id"}})
        assert invalid_res["structuredContent"]["valid"] is False
        assert len(invalid_res["structuredContent"]["errors"]) > 0

        unknown = mcp_server.call_tool("nonexistent", {})
        assert unknown["isError"] is True

    def test_handle_message_lifecycle_and_errors(self) -> None:
        init_supported = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        )
        assert init_supported is not None
        assert init_supported["result"]["protocolVersion"] == "2025-03-26"
        assert init_supported["result"]["serverInfo"] == mcp_server.SERVER_INFO

        init_fallback = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}
        )
        assert init_fallback is not None
        assert init_fallback["result"]["protocolVersion"] == mcp_server.SUPPORTED_PROTOCOL_VERSIONS[0]

        assert mcp_server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
        assert mcp_server.handle_message({"jsonrpc": "2.0", "method": "ping"}) is None
        assert mcp_server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "ping"}) == {
            "jsonrpc": "2.0",
            "id": 3,
            "result": {},
        }

        tools_list = mcp_server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        assert tools_list is not None
        assert [t["name"] for t in tools_list["result"]["tools"]] == ["plan_episode", "validate_episode_schema"]

        bad_args = mcp_server.handle_message(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "plan_episode", "arguments": []}}
        )
        assert bad_args is not None
        assert bad_args["error"]["code"] == -32602

        missing_method = mcp_server.handle_message({"jsonrpc": "2.0", "id": 6, "method": "unknown/method"})
        assert missing_method is not None
        assert missing_method["error"]["code"] == -32601

    def test_serve_stdio_handles_parse_error_blank_and_non_dict(self) -> None:
        raw_input = "\n".join(
            [
                "",
                "{invalid json",
                json.dumps([1, 2, 3]),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}),
            ]
        ) + "\n"
        out = io.StringIO()
        mcp_server.serve_stdio(input_stream=io.StringIO(raw_input), output_stream=out)
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        assert len(responses) == 2
        assert responses[0]["error"]["code"] == -32700
        assert responses[0]["id"] is None
        assert responses[1] == {"jsonrpc": "2.0", "id": 10, "result": {}}

    def test_stdio_subprocess_end_to_end(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "plan_episode", "arguments": {"topic": "FastAPI async", "aspect_ratio": "3:4"}},
            },
        ]
        stdin_data = "\n".join(json.dumps(req) for req in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(SERVER_SCRIPT)],
            input=stdin_data,
            text=True,
            encoding="utf-8",
            capture_output=True,
            check=True,
            timeout=15,
        )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        assert [r["id"] for r in responses] == [1, 2, 3]
        assert responses[0]["result"]["protocolVersion"] == "2025-06-18"
        assert len(responses[1]["result"]["tools"]) == 2
        planned = responses[2]["result"]["structuredContent"]
        assert planned["valid"] is True
        assert planned["episode"]["aspect_ratio"] == "3:4"

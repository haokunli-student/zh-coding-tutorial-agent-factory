"""RSI round 13 regressions: invalid UTF-8 / lone surrogates / deep nesting
must fail structured, guard must not echo secret keys, ffprobe output is
type-checked, MP4 box counts are bounded."""
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))

import mcp_server  # noqa: E402
import media_probe  # noqa: E402
import publish_gate  # noqa: E402
from content_guard_adapter import guard_episode_content  # noqa: E402
from placeholder_media import placeholder_mp4_bytes  # noqa: E402

EP = {
    "episode_id": "ep1", "title": "标题", "language": "zh-CN",
    "aspect_ratio": "16:9", "publish_targets": ["bilibili"],
    "sections": [{"id": "s1", "narration": "中文旁白", "duration_sec": 20}],
}


def _setup(tmp_path):
    factory = tmp_path / "factory"
    (factory / "src").mkdir(parents=True)
    (factory / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")
    cfg = tmp_path / "ep.json"
    cfg.write_text(json.dumps(EP, ensure_ascii=False), encoding="utf-8")
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    return factory, cfg, art


def test_invalid_utf8_config_structured_render_and_publish(tmp_path):
    factory, cfg, art = _setup(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_bytes(b'{"episode_id":"ep1","\xff":1}')
    r = mcp_server.call_tool("render_episode", {
        "episode_id": "ep1", "episode_config_path": str(bad),
        "factory_root": str(factory), "output_root": str(tmp_path / "out")})
    assert r["isError"]
    r = publish_gate.evaluate_publish_request(
        episode_id="ep1", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(bad), audit_log_path=tmp_path / "a.jsonl")
    assert r["status"] == "validation_failed"


def test_corrupt_approval_state_invalid_utf8(tmp_path):
    factory, cfg, art = _setup(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.json").write_bytes(b"\xff\xfe{}")
    r = publish_gate.evaluate_publish_request(
        episode_id="ep1", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), audit_log_path=state / "a.jsonl")
    assert r["status"] == "dry_run_passed"  # corrupt state treated as empty
    state2 = tmp_path / "state2"
    state2.mkdir()
    (state2 / ".approval_secret").write_bytes(b"\xff" * 40)
    r = publish_gate.evaluate_publish_request(
        episode_id="ep1", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(cfg), audit_log_path=state2 / "a.jsonl")
    assert r["status"] == "validation_failed"  # fail closed, no crash


def test_lone_surrogate_extra_field_blocked_not_crash(tmp_path):
    factory, cfg, art = _setup(tmp_path)
    sur = dict(EP, note="bad\ud800x")
    scfg = tmp_path / "sur.json"
    scfg.write_text(json.dumps(sur, ensure_ascii=True), encoding="utf-8")
    r = publish_gate.evaluate_publish_request(
        episode_id="ep1", channel="bilibili", artifact_path_raw=str(art),
        episode_config_path_raw=str(scfg), audit_log_path=tmp_path / "a.jsonl")
    assert r["status"] == "validation_failed"
    assert any(v["code"] == "LONE_SURROGATE"
               for v in r["guard_report"]["violations"])


def test_audit_readback_deep_nesting(tmp_path):
    audit = tmp_path / "deep.jsonl"
    # Depth 200 exceeds _redact_record's depth cap (50) while staying within
    # json.loads's recursion limit on Python 3.10+, verifying safe truncation.
    audit.write_text(
        '{"episode_id":"ep1","x":' + "[" * 200 + "]" * 200 + "}\n"
        '{"episode_id":"ep1","x":' + "[" * 3000 + "]" * 3000 + "}\n"
        '{"episode_id":"ep2","status":"dry_run_passed"}\n',
        encoding="utf-8",
    )
    records = publish_gate.read_publish_audit(audit)
    assert any(r.get("episode_id") == "ep1" and "<too deep>" in json.dumps(r) for r in records)
    assert any(r.get("episode_id") == "ep2" for r in records)


def test_corrupt_latest_pointer_treated_absent(tmp_path):
    factory, cfg, art = _setup(tmp_path)
    epdir = tmp_path / "out" / "ep1"
    epdir.mkdir(parents=True)
    (epdir / "latest.json").write_bytes(b"\xff{}")
    r = mcp_server.call_tool("render_episode", {
        "episode_id": "ep1", "episode_config_path": str(cfg),
        "factory_root": str(factory), "output_root": str(tmp_path / "out"),
        "dry_run": True})
    assert not r["isError"]


def test_guard_does_not_echo_secret_key_and_scans_tuples():
    secret = "sk-" + "A" * 30
    r = guard_episode_content({"title": "t", "meta": {secret: "稳赚不赔"}})
    assert secret not in json.dumps(r)
    r = guard_episode_content({"title": "t", "note": (secret,)})
    assert not r["passed"]


def test_guard_banned_terms_capped(tmp_path):
    r = mcp_server.call_tool("guard_content", {
        "episode": EP, "banned_terms": ["x"] * 1001})
    assert r["isError"]


def _box(t, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), t) + payload


def test_mp4_box_count_bounded(tmp_path):
    many = tmp_path / "many.mp4"
    many.write_bytes(
        _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
        + _box(b"free") * 5000
        + _box(b"mdat", b"\x00" * 20000))
    r = media_probe.probe_mp4_container(many)
    assert len(r["boxes"]) <= 1000
    assert r["errors"]


def test_ffprobe_malformed_output_type_checked(tmp_path):
    art = tmp_path / "v.mp4"
    art.write_bytes(placeholder_mp4_bytes())
    cases = [
        "[1,2]",
        '{"streams":[1],"format":{"duration":"5"}}',
        '{"streams":[{"codec_type":"video","codec_name":"h264",'
        '"width":"1920","height":1080}],"format":{"duration":"5"}}',
        '{"streams":[{"codec_type":"video","codec_name":"h264",'
        '"width":1920,"height":1080},{"codec_type":"audio",'
        '"codec_name":"aac"}],"format":{"duration":"inf"}}',
        '{"streams":[],"format":"x"}',
    ]
    for i, out in enumerate(cases):
        fake = tmp_path / f"ff{i}.py"
        fake.write_text(f"#!/usr/bin/env python3\nprint({out!r})\n")
        fake.chmod(0o755)
        r = media_probe._probe_with_ffprobe(art, str(fake))
        assert r["errors"], out


def test_tools_call_falsy_non_dict_arguments_rejected():
    for args in ([], 0, "", False):
        r = mcp_server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "plan_episode", "arguments": args}})
        assert r["error"]["code"] == -32602


def test_plan_topic_control_chars_stripped():
    r = mcp_server.call_tool("plan_episode", {"topic": "a\x1b[31mred\x07bell"})
    title = r["structuredContent"]["episode"]["title"]
    assert "\x1b" not in title and "\x07" not in title

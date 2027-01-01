# Local Remotion Integration & Troubleshooting Checklist

Use this guide when switching `render_episode` from `backend="placeholder"` to `backend="remotion"` against a local checkout of `haokunli-student/zh-coding-tutorial-factory`.

## 1. Pre-flight Checks

- [ ] `pytest` passes in `zh-coding-tutorial-agent-factory`.
- [ ] `factory_root` contains `package.json`, `remotion.config.ts`, and `node_modules/.bin/remotion` (or offline `npx`).
- [ ] `entry_point` (default `src/index.ts`) exists under `factory_root`; pass `require_entrypoint: true` to fail fast.
- [ ] `composition_id` (default `TutorialEpisode`) matches the exported `<Composition id="..." />` in `factory_root`.

## 2. Props Mapping Check

`render_runner.py` writes `<stage_dir>/episode.props.json` using `agent/props_adapter.py:build_factory_input_props`:

```json
{
  "episodeId": "ep-...",
  "title": "...",
  "language": "zh-CN",
  "render": {
    "aspectRatio": "16:9",
    "resolution": "1080p",
    "fps": 30,
    "estimatedDurationSec": 130
  },
  "publishTargets": ["bilibili", "weixin-channels", "xiaohongshu"],
  "sections": [{ "id": "hook", "narration": "...", "codeSnippet": "", "durationSec": 20 }],
  "sourceEpisode": { "...": "original EpisodeConfig" }
}
```

## 3. Common Failure Modes

| Symptom / Error Code | Likely Cause | Fix |
| --- | --- | --- |
| `RENDER_SETUP_ERROR` | `entry_point` missing or `remotion` / `npx` not found | Install dependencies in `factory_root` or verify `entry_point`. |
| `RENDER_TIMEOUT` | Render exceeded `timeout_sec` | Raise `timeout_sec` or lower `resolution`/`fps`/`remotion_concurrency`. |
| `RENDER_STALLED` | No stdout/stderr bytes for `stall_timeout_sec` | Inspect `<run_id>.failed/render.log` for Chromium launch hang. |
| `RENDER_LOCK_TIMEOUT` | Another render holds `.render.lock` | Wait for active render; remove stale `.render.lock` only after confirming no PID is alive. |
| `CONTENT_GUARD_FAILED` | Secret pattern or banned term in copy | Clean text via `guard_content` report, or pass `skip_guard: true` only when reviewed. |
| `APPROVAL_TOKEN_MISMATCH` | Artifact or episode config changed after dry-run | Re-run `publish_channel` with `dry_run: true` and review the new `expected_approval_token`. |

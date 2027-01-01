# Migrating `zh-coding-tutorial-factory` into an Agent Project

Source repository: `haokunli-student/zh-coding-tutorial-factory`

## Asset Mapping

| Source Asset | Agent Role | Recommended Integration |
| --- | --- | --- |
| `GEMINI_PROMPT.md` | System / Planner prompt | Version as prompt templates; pair with `contracts/episode.schema.json`. |
| `episode.config.json` | Episode state contract | Validate before `render_episode`; keep artifacts deterministic. |
| `tools/weixin-channels/content_guard.py` | Pre-publish guard tool | Expose as a pure read/check MCP tool (`side_effects: "none"`). |
| `tools/weixin-channels/web_publisher.py` | Channel publisher | Wrap behind an explicit approval gate; avoid headless auth secrets in repo. |
| `tools/xiaohongshu/batch_numpy.py` & `web_publisher.py` | Cover/batch + publish | Split asset generation (safe) from browser publishing (gated). |

## Security Notes

- Never commit session cookies, QR login states, or Playwright profiles.
- Keep `publish_channel` behind human approval (`requires_approval: true`).

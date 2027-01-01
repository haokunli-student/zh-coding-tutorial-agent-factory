# Multi-Asset Risk Studio — Read-Only MCP Tool Contract (Proposal)

A minimal read-only MCP specification for wrapping deterministic risk calculations from [`haokunli-student/multi-asset-risk-studio`](https://github.com/haokunli-student/multi-asset-risk-studio) so LLM agents can query portfolio metrics without hallucinating math.

## Proposed Tools (`side_effects: "none"`)

| Tool Name | Key Inputs | Structured Output |
| --- | --- | --- |
| `compute_var_cvar` | `returns` (float list) or `dataset_id`, `confidence` (`0.95` \| `0.99`), `window` (int) | `var`, `cvar`, `method`, `sample_size` |
| `detect_hmm_regime` | `dataset_id`, `n_states` (`2` \| `3`), `causal` (bool) | `current_regime`, `state_probs`, `transition_matrix` |
| `stress_test_crisis` | `weights` (ticker → float), `scenario` (`2008_gfc` \| `2020_covid` \| `2022_rate_shock`) | `max_drawdown`, `cumulative_return`, `worst_day`, `recovery_days` |

## Guardrails

- Pure read-only deterministic execution; no live trading or broker keys.
- Return `sample_size`, `window`, and `scenario` dates alongside every metric for auditability.

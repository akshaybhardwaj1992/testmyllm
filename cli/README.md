# testmyllm CLI

Run TestMyLLM evaluations from CI and gate releases on the result. Standard library only.

```bash
pip install ./cli
export TESTMYLLM_URL=https://testmyllm.example.com
export TESTMYLLM_TOKEN=tml_...            # Settings -> Integrations -> API tokens (project-scoped)

# Run a suite with a config, compare to a baseline, fail on the gate
testmyllm run --suite 3 --config docs/examples/run-config.json --baseline 2 --gate 1 --fail-on-gate

# Repeat an earlier run exactly (same pinned dataset version, models, metrics, judge)
testmyllm run --rerun 42 --gate 1 --baseline 2 --fail-on-gate

# Evaluate a gate on a run that already finished
testmyllm gate --run 42 --gate 1 --baseline 2 --fail-on-gate

# Security scan of an authorized target (model, connector/chat API, or agent) + security gate
testmyllm security --target 2 --attack-set 1 --attack-set 2 --attempts 2 --judge 1 --budget 0.2 \
  --gate 1 --fail-on-gate          # --category prompt_injection ... to limit, --documents-planted for RAG
testmyllm gate --run 57 --security-gate 1 --fail-on-gate

# Quality gates work on any run type, including agent and voice runs started in the app or via the API
testmyllm gate --run 63 --gate 2 --fail-on-gate
```

Voice runs (D33) have no dedicated command yet: upload calls with `POST /api/v1/projects/{id}/voice-call-sets`,
start a run with `POST /api/v1/voice-runs` (same token), then gate it with `testmyllm gate --run <id>`.

To test your own chatbot, use a config with `"run_type": "rag"` and an output
`{"label": "Chatbot", "source": "rag_api", "connector_id": 3}`. The connector handles PUT/PATCH,
streaming (SSE) replies and auto-refreshing bearer tokens (see the main README).

| Exit code | Meaning |
|---|---|
| 0 | Run completed and the gate passed (or no gate was given) |
| 1 | The quality gate failed (`--fail-on-gate`) |
| 2 | Infrastructure or usage error: bad arguments, HTTP/auth error, run failed or was cancelled (e.g. budget cap), timeout |

Config (`--config`): the body of `POST /api/v1/test-runs` minus the data source, e.g.
`judge_config_id`, `metrics`, `outputs`, `repeats`, `budget_usd`, `run_type`. See
`docs/examples/run-config.json`. On GitHub, a step summary with the gate table is written automatically;
`--report-html` saves the HTML report; `--json` prints machine-readable output.

GitHub Action: `.github/actions/testmyllm` (sample workflow: `.github/workflows/llm-regression.example.yml`).

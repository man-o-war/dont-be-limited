# Account Intelligence on a Moving Ledger

A local account assistant for a B2B manufacturer. It answers from scoped, versioned ledger snapshots, reconciles terms across sources, and proposes prospective payment-term changes. Finance approves a specific version and the ERP rechecks that version before it writes.

## Start the stack

Use macOS or Linux with `uv`, Python 3.12 or later, and a configured model. The reference run used an already loaded `bonsai-2` model on a local Ollama server.

```bash
uv run --locked ledger-demo
```

The launcher prompts for a provider and model, checks structured output, starts the four stand-ins and the agent as five FastAPI processes, and loads the seed. It prints each Swagger URL and writes the local connection manifest to `var/ledger-demo/api.json`. Keep the manifest local. It contains demo session tokens and the fixture-control key. Stop the stack with Ctrl+C. Restarting the same state directory preserves its clock, approvals, and history.

For unattended runs, set `LEDGER_MODEL_PROVIDER` and `LEDGER_MODEL`. Supported providers are `ollama`, `openai`, and `openrouter`. Hosted providers use `OPENAI_API_KEY` or `OPENROUTER_API_KEY`. Use `OLLAMA_BASE_URL` for a custom Ollama endpoint. The default seed anchor is the current UTC date. The accounting zone is Asia/Kolkata. The [review guide](REVIEW.md) uses an isolated directory and a pinned replay date.

## Ask a question

In a second terminal with `curl` and `jq`:

```bash
manifest=var/ledger-demo/api.json
agent=$(jq -er '.urls.agent' "$manifest")
rep=$(jq -er '.sessions["rep-west"]' "$manifest")
curl -fsS "$agent/agent/ask" \
  -H "Authorization: Bearer $rep" -H 'Content-Type: application/json' \
  -d '{"account_ref":"Kumar Traders","question":"What does KT-A owe now, and can I request 30-day terms this week?"}' |
  jq '{status, answer, run_id}'
```

Pass the `conversation_id` into a follow-up. Retrieve the explanation at `GET /agent/runs/{run_id}` with the original actor’s currently authorized session. The fixture contains rep, buyer, delegate and finance sessions for the same account. The [review guide](REVIEW.md) walks through stale proposals, execution and the interest policy change.

## Evaluate

```bash
uv run --locked python -m unittest discover -s evals -p test_reference.py
uv run --locked python -m unittest discover -s tests
uv run --locked python -m evals.run --mode scripted --anchor-date 2030-01-02
LEDGER_MODEL_PROVIDER=ollama LEDGER_MODEL=bonsai-2 \
  uv run --locked python -m evals.run --mode live --anchor-date 2030-01-02
```

The runner creates fresh service state per case or follow-up chain and writes its report under `var/evals/`. Add repeatable `--case` flags to focus a run. Scripted mode also supports `--transport asgi` in environments without loopback sockets. Expected results live in [evals/expected.json](evals/expected.json). The independent reference tests calculate financial checkpoints from the fixture without importing the production projection.

| Evidence | Result |
| --- | --- |
| Scripted HTTP run | 28 questions and 11 scenarios passed |
| Live Ollama/Bonsai-2 run | 28 questions and 11 scenarios passed across 41 case and variant results |
| Live ask latency | Median 9.69 seconds across 40 asks, one model call per ask |
| Live trace evidence | 35 saved runs with tool calls, validation and answers |
| Raw planner intent | 17 of 27 scored questions passed before deterministic grounding |

[Design note](DESIGN.md) · [Live evaluation results](EVALUATION_RESULTS.json) · [Live run log](RUN_LOG.jsonl)

## License

This project is licensed under the [GNU General Public License, version 3 only](LICENSE) (GPL-3.0-only).

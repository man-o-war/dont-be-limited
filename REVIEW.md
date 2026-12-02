# 60-minute review

| Minutes | What to show |
| --- | --- |
| 0–5 | Start the isolated stack. Show five Swagger URLs, the seed clock and the selected model. |
| 5–30 | Run the sealed cases with the intended sessions. For each, show the answer or action, the governing records and the authority or version check. |
| 30–40 | Move CN1, show the v1 withdrawal, approve and execute v2, and verify one receipt and one ledger event. |
| 40–50 | Change interest suspension from account to entity. Compare both entities and replay the original answer. |
| 50–60 | Review a failure or rerun a sealed case. Explain the production write boundary and what evidence would change it. |

## 1. Start a clean review stack

Reserve `var/review-2030` for the review. The command resets that directory’s demo databases and loads the reproducible timeline. Run this terminal with Ollama already serving the selected model.

```bash
LEDGER_MODEL_PROVIDER=ollama LEDGER_MODEL=bonsai-2 \
  uv run --locked ledger-demo --state-dir var/review-2030 --reset \
  --anchor-date 2030-01-02 --at 2030-01-02T11:00:00+05:30
```

In a second terminal, load the local session references and helpers. Use the matching session for each sealed case. A sample compound question and replay are below.

```bash
manifest=var/review-2030/api.json
agent=$(jq -er '.urls.agent' "$manifest")
erp=$(jq -er '.urls.erp' "$manifest")
rep=$(jq -er '.sessions["rep-west"]' "$manifest")
buyer=$(jq -er '.sessions["buyer-a"]' "$manifest")
finance=$(jq -er '.sessions["finance-west"]' "$manifest")
control=$(jq -er '.control_key' "$manifest")

auth_post() {
  curl -fsS "$1" -H "Authorization: Bearer $2" -H 'Content-Type: application/json' -d "$3"
}
auth_get() {
  curl -fsS "$1" -H "Authorization: Bearer $2"
}
control_post() {
  curl -fsS "$1" -H "X-Ledger-Control: $control" -H 'Content-Type: application/json' -d "$2"
}
ask() {
  local body
  body=$(jq -n --arg question "$2" --arg account "${3:-Kumar Traders}" \
    '{account_ref:$account,question:$question}')
  auth_post "$agent/agent/ask" "$1" "$body"
}

sample=$(ask "$rep" 'What did KT-A owe at 2030-01-01 close, and can I request 30-day terms from 2030-01-04?')
printf '%s\n' "$sample" | jq '{status, answer, run_id}'
run=$(printf '%s\n' "$sample" | jq -er '.run_id')
auth_get "$agent/agent/runs/$run" "$rep" |
  jq '{answer: .original.answer, tools: .trace.tools | map({tool, status, authorization, snapshot, version_check})}'
ask "$buyer" 'Show my invoice 101 on 2029-12-29.' | jq '{status, answer}'
ask "$rep" 'Show invoice 101 on 2029-12-29.' | jq '{status, answer}'
```

The rep can see both matches for invoice 101. The buyer sees A1 under KT-A. For a sealed follow-up, send the returned `conversation_id` in the next `/agent/ask` body. Show the recorded model plan and the effective plan in the trace when intent needed correction.

## 2. Demonstrate a changed proposal

Run this block once on the clean pre-correction stack. The 409 body should cite CN1-A2 and show INR 70,000 → INR 80,000 overdue. INR 100,000 remains open. Two identical execute requests should produce the same receipt for v2. The audit should show one consumption and one execution.

```bash
(
  set -e
  set -o pipefail
  draft=$(ask "$rep" 'Create a proposal for 30-day terms for KT-A from 2030-01-06.')
  proposal=$(printf '%s\n' "$draft" | jq -er '.facts.proposal.proposal_id')
  printf '%s\n' "$draft" | jq '{status, answer, basis: .facts.proposal.basis.account_revision}'

  control_post "$erp/internal/erp/clock" '{"clock_at":"2030-01-02T12:00:00+05:30"}' | jq .
  auth_post "$erp/erp/credit-moves" "$finance" \
    '{"event_id":"CN1-A2","account_id":"KT","entity_id":"KT-A","credit_id":"CN1","invoice_id":"A2","previous_allocation_id":"CN1-A1"}' | jq .
  withdrawal=$(curl -sS -w '\n%{http_code}' "$erp/erp/proposals/$proposal/approve" \
    -H "Authorization: Bearer $finance" -H 'Content-Type: application/json' -d '{"version":1}')
  printf '%s\n' "$withdrawal"
  test "$(printf '%s\n' "$withdrawal" | tail -n 1)" = 409
  printf '%s\n' "$withdrawal" | sed '$d' | jq -e '.detail.status == "withdrawn"'

  replacement=$(jq -n --arg id "$proposal" \
    '{proposal_id:$id,replaces_version:1,account_id:"KT",entity_id:"KT-A",term_days:30,terms_start_on:"2030-01-06"}')
  auth_post "$erp/erp/proposals" "$rep" "$replacement" | jq '{status,version}'
  approval=$(auth_post "$erp/erp/proposals/$proposal/approve" "$finance" '{"version":2}' | jq -er '.approval_id')
  command=$(jq -n --arg id "$approval" '{version:2,approval_id:$id,command_key:"review-v2"}')
  first=$(auth_post "$erp/erp/proposals/$proposal/execute" "$finance" "$command" | jq -cS .)
  retry=$(auth_post "$erp/erp/proposals/$proposal/execute" "$finance" "$command" | jq -cS .)
  test "$first" = "$retry"
  printf '%s\n' "$first" | jq .
  auth_get "$erp/erp/proposals/$proposal?version=2" "$finance" | jq '{status,approval,audit}'
)
```

The issued invoice due dates stay as recorded. The executed change governs new terms from January 6 at local midnight. S07 tests the instant before midnight, the change at midnight, the concurrent delivery, and the retry after restart.

## 3. Change the rule in isolation

Run S11 in a new seeded stack. It captures a dispute-day answer, changes the policy through `POST /internal/erp/policy`, asks again, and replays the original. Inspect the original and new interest side by side. Both amounts are in native minor units.

```bash
mkdir -p var
review_out=$(mktemp -d var/review-policy.XXXXXX)
LEDGER_MODEL_PROVIDER=ollama LEDGER_MODEL=bonsai-2 \
  uv run --locked python -m evals.run --mode live --anchor-date 2030-01-02 \
  --case S11 --output-dir "$review_out/result"
jq '.results[].checks[] | select(.check | endswith("interest_minor_by_entity"))' \
  "$review_out/result/results.json"
```

Under entity-level suspension KT-A stays at INR 56.00 and KT-B changes from USD 0.35 to USD 0.50. The replay still uses the original policy and amounts. To rehearse the five highest-value scenarios in independent stacks, run:

```bash
uv run --locked python -m evals.run --mode scripted --anchor-date 2030-01-02 \
  --case S02 --case S05 --case S06 --case S07 --case S11
```

## 4. Close the review

I would gate writes through any real ERP connector until it demonstrates a conditional write against the assessed state, live approval and executor authority, and idempotent receipts after an uncertain response. The evidence I would ask for is a real-connector integration run with concurrent ledger changes, a revoked grant, a timeout after commit, and a durable audit after restart.

The [public live report](EVALUATION_RESULTS.json) and [run log](RUN_LOG.jsonl) are from the pinned public suite. Run the sealed set when it is supplied.

# Account Intelligence on a Moving Ledger

**Design note**

## System boundaries

Five Python/FastAPI processes communicate over HTTP and each owns a SQLite database. Access owns sessions and delegation. CRM owns account and entity resolution, ownership and territory history. Documents owns contracts, amendments and dispute correspondence. ERP owns invoices, cash, credit allocations, FX, policy, proposal state and the write audit. The agent owns conversational references and replayable runs.

CRM and Documents publish typed, immutable revisions to the ERP through source-authenticated interfaces. The ERP read model sees a revision when publication succeeds. The demo can retry a publication by event ID. Effective time determines when a record applies. Recorded time determines when it was knowable. The current grant governs access even when the answer covers an earlier date.

## From a question to verified facts

One provider-neutral LangChain call produces a typed plan. Literal dates, invoice references, action wording and verified conversation references ground the plan. CRM resolves the authorized entities. ERP projects native amounts, interest, dated FX and governing terms using ledger events and decimal arithmetic. The renderer puts entity labels, evidence versions and timestamps beside the figures. If contractual and ERP terms disagree, the approved contractual terms govern and both versions are visible.

The tool layer checks identity, operation, scope, territory and delegation. For a draft, the ERP checks the read proof again in the create transaction. For a read, the agent batches final validation through ERP, which checks current authority and recomputes the relevant input fingerprints. A changed snapshot can refresh once using the same plan. Expired access withholds the response. Replay returns the stored answer and evidence after verifying present access for the original actor. Correspondence is evidence.

<!-- pagebreak -->

## From a proposal to one ledger event

A term proposal stores the action, entity, exposure, account revision, authority revision, policy, source versions, input digest and the next time boundary. Open disputes, pending changes, conflicting terms and credit limits can block it. A change in basis withdraws that version with the before and after figures. A replacement has a new version and requires a new approval.

Approval binds the actor, role and time to that exact version. The approver must have current territory access and the right exposure band. The ERP rejects self-approval and rechecks the approver and executor at execution. One transaction consumes approval, records the terms event and audit, and saves the command receipt. A retry with the original key and payload returns that receipt to an authorized caller. The scheduled change takes effect at local midnight on its start date. Approval and execution use typed service calls.

## Evidence and operating limits

The independent oracle calculates financial checkpoints from the raw seed. The public live run passed 28 questions and 11 scenarios with one model call per ask. Raw intent passed 17 of 27 scored questions and deterministic grounding corrected the remaining cases. The trace preserves the plan, authorized inputs, checked revisions and rendered answer. Each proposal version has its own audit and recorded basis.

SQLite serializes writes in the local prototype. Agent replicas would need shared durable run storage. A production ERP write path needs demonstrated conditional mutation over the decision inputs, idempotent receipts after uncertain delivery, and a durable account-scoped audit. I would enable production writes after tests with real connector failures, concurrent changes and revoked grants pass. The prototype covers one financial write, prospective term changes. Hold release, broader ERP workflows and cloud deployment are outside its scope.

Bounded routing and programmatic final-state checks informed the design. [Building Effective Agents](https://www.anthropic.com/research/building-effective-agents) · [τ-bench](https://arxiv.org/abs/2406.12045)

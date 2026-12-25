# Changelog

All notable changes to the standalone CrewAI integration are recorded here.

## 2.1.0 - Unreleased

- Add a bounded, metadata-only observable runtime around every Suwappu SDK operation.
- Add typed transport and protocol failures without logging prompts, tool arguments, credentials, wallets, or response bodies.
- Treat HTTP 408, 5xx, transport timeouts/failures, and malformed managed-execution successes as outcome-unknown.
- Validate quote and managed-execution identifiers before presenting them as usable results.
- Explicitly disable CrewAI cache, memory, and crew sharing in the financial planning path.
- Add an operations/runbook guide, dependency auditing, Ruff gates, Dependabot, and a clean wheel-install contract.
- **Fixed (money safety):** treat an HTTP 400 without a `success` field as outcome-unknown. The API returns it for a broadcast it could not confirm; it was reported as a rejection, which invited a second trade.
- **Fixed (money safety):** treat a non-JSON success response, and a returned swap with status `unknown` or `failed`, as outcome-unknown.
- Fix swap history, which failed as soon as the agent had one swap.
- Fix managed execution for agents that have both an EVM and a Solana wallet.
- Bind quotes to the managed wallet by default and mark unbound ones `price_only`. Suwappu refuses to execute unbound quotes.
- Support trades deferred by an organization policy: `ManagedExecutionAwaitingApproval`, `--approval-status`, and `--approval-id`.
- Report a policy or signing outage as `ManagedExecutionUnavailable` instead of an unknown outcome.
- **Changed:** `--execute-quote` exits with 3 when an approval is needed and 4 when the outcome is unknown; both were 2. Submitted receipts gain `state` and `approval_id`.
- **Changed:** the portfolio tool returns `balances` and `coverage`, because the API lists native coins only.
- Label amounts in the simulation, prepare and history tools as smallest-unit integers, so a model does not report them as token amounts, and say that a recorded `to_amount` is the quoted output.
- Name failed and unverified checks when a simulation blocks execution.
- **Changed:** require Python 3.11 and CrewAI 1.15.54. CrewAI no longer installs ChromaDB, so the audit exception is gone.
- Add CodeQL analysis for the Python adapter.
- Document contributor release gates and non-negotiable execution/idempotency invariants.

## 2.0.0 - 2026-08-07

- Upgrade to CrewAI 1.15.x native async tools and structured Pydantic output.
- Remove managed execution from the model tool surface.
- Add the deterministic exact-quote host execution path with durable idempotency.
- Add same-chain/cross-chain quoting, simulation, unsigned transaction preparation, wallet discovery, and swap-history reconciliation.
- Add the paid-product builder guide and Python 3.10/3.13 behavioral CI.

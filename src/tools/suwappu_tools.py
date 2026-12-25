"""CrewAI tools plus a deliberately non-agent managed-execution boundary."""

from __future__ import annotations

import json
import os
import re
from typing import Any
from urllib.parse import quote as url_quote

from crewai.tools import tool
from suwappu import SuwappuError, create_client

from src.runtime import (
    SuwappuProtocolError,
    SuwappuTransportError,
    call_suwappu,
)

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

# Quotes report token amounts; these results do not, and a model reads them.
_BASE_UNITS = (
    "are in each token's smallest unit, not token amounts: divide by 10^decimals "
    "(see List tokens) before reporting them"
)


class ManagedExecutionOutcomeUnknown(RuntimeError):
    """The trade may have executed and no response proves otherwise."""

    def __init__(
        self,
        *,
        quote_id: str,
        approved_intent_id: str,
        status: int | None = None,
        swap_id: int | None = None,
        tx_hash: str | None = None,
        approval_id: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.quote_id = quote_id
        self.approved_intent_id = approved_intent_id
        self.status = status
        self.swap_id = swap_id
        self.tx_hash = tx_hash
        self.approval_id = approval_id
        message = (
            "Managed execution outcome is unknown; funds may have moved. Do not start "
            "a new trade. Check swap history first. Only if this trade is not there, "
            "quote the identical terms again and submit with the same approved_intent_id."
        )
        if swap_id is not None:
            message += f" Swap {swap_id} needs a human to check it on-chain."
        if detail:
            message += f" Server said: {detail}"
        super().__init__(message)

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": "outcome_unknown",
            "approved_intent_id": self.approved_intent_id,
            "approval_id": self.approval_id,
            "swap_id": self.swap_id,
            "tx_hash": self.tx_hash,
        }


class ManagedExecutionAwaitingApproval(RuntimeError):
    """Suwappu's organization policy deferred the trade; nothing was sent."""

    def __init__(
        self,
        *,
        approved_intent_id: str,
        approval_id: str,
        expires_at: str | None = None,
        reason: str | None = None,
    ) -> None:
        self.approved_intent_id = approved_intent_id
        self.approval_id = approval_id
        self.expires_at = expires_at
        self.reason = reason
        super().__init__(
            f"Nothing was sent: approval {approval_id} is pending under the organization "
            "policy. Persist it with the intent, wait for 'approved', then submit it "
            "with the same approved_intent_id."
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": "awaiting_approval",
            "approved_intent_id": self.approved_intent_id,
            "approval_id": self.approval_id,
            "expires_at": self.expires_at,
            "reason": self.reason,
        }


class ManagedExecutionUnavailable(RuntimeError):
    """Suwappu reports that the swap was not executed and may be retried later."""

    def __init__(
        self, *, approved_intent_id: str, detail: str, approval_id: str | None = None
    ) -> None:
        self.approved_intent_id = approved_intent_id
        self.approval_id = approval_id
        message = (
            f"No swap was executed: {detail} Retry after a minute with the same "
            "approved_intent_id. A token approval may already have been sent."
        )
        if approval_id:
            message += (
                " The organization approval may be used up; if so, submit a fresh "
                "quote without it."
            )
        super().__init__(message)


def _get_client():
    return create_client(api_key=os.environ.get("SUWAPPU_API_KEY", ""))


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    return value


def _as_tool_output(value: Any) -> str:
    return json.dumps(_jsonable(value), default=str, sort_keys=True)


def _validate_idempotency_key(value: str) -> str:
    key = value.strip()
    if not _IDEMPOTENCY_KEY.fullmatch(key):
        raise ValueError(
            "approved_intent_id must be 1-64 characters using only "
            "letters, numbers, _, ., :, or -"
        )
    return key


def _validate_quote_response(value: Any) -> None:
    quote_id = getattr(value, "quote_id", None)
    if not isinstance(quote_id, str) or not quote_id.strip():
        raise SuwappuProtocolError("get_quote")


def _validate_execution_response(value: Any) -> None:
    if not isinstance(value, dict):
        raise SuwappuProtocolError("execute_managed_swap")
    if _is_pending_approval(value):
        return
    swap_id = value.get("swap_id")
    status = value.get("status")
    if value.get("success") is not True:
        raise SuwappuProtocolError("execute_managed_swap")
    if not isinstance(swap_id, int) or isinstance(swap_id, bool) or swap_id <= 0:
        raise SuwappuProtocolError("execute_managed_swap")
    if not isinstance(status, str) or not status.strip():
        raise SuwappuProtocolError("execute_managed_swap")


def _validate_history_response(value: Any) -> None:
    swaps = value.get("swaps") if isinstance(value, dict) else None
    if not isinstance(swaps, list) or not all(
        isinstance(swap, dict) and "swap_id" in swap and "status" in swap
        for swap in swaps
    ):
        raise SuwappuProtocolError("get_swap_history")


def _validate_approval_response(value: Any) -> None:
    if not isinstance(value, dict) or not isinstance(value.get("status"), str):
        raise SuwappuProtocolError("get_approval")


def _is_pending_approval(body: dict[str, Any]) -> bool:
    return body.get("success") is False and body.get("status") == "pending"


def _error_body(exc: SuwappuError) -> dict[str, Any]:
    try:
        body = json.loads(exc.body)
    except (TypeError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _error_detail(exc: SuwappuError) -> str | None:
    body = _error_body(exc)
    detail = body.get("message") or body.get("error")
    return str(detail) if detail else None


def _was_not_executed(exc: SuwappuError, *, resubmitting_approval: bool) -> bool:
    """Whether a /swap/execute error proves that this call moved nothing.

    The API also returns HTTP 400 for a broadcast it could not confirm. That body
    has no ``success`` field; an ordinary refusal always has ``success: false``.
    """
    body = _error_body(exc)
    if resubmitting_approval and (
        exc.status == 409 or body.get("status") == "consumed"
    ):
        return False  # another submission already used this approval
    if exc.status == 400:
        return body.get("success") is False
    return 400 < exc.status < 500 and exc.status != 408


def _is_unavailable(exc: SuwappuError) -> bool:
    body = _error_body(exc)
    return (
        exc.status == 503
        and body.get("success") is False
        and (
            body.get("code") == "POLICY_CHECK_UNAVAILABLE"
            or body.get("error_code") == "UPSTREAM_ERROR"
        )
    )


async def _request(client: Any, method: str, path: str, **kwargs: Any) -> Any:
    """Read the raw response body where the pinned SDK's models do not fit it.

    ``list_swaps`` requires ``id`` (the API sends ``swap_id``), ``approvals.get``
    requires ``id`` (the API sends ``approval_id``), and ``execute_managed_swap``
    drops the ``approval_id`` of a deferred trade.
    """
    return await client._request(method, path, **kwargs)


async def _managed_wallet_address(client: Any, chain_type: str) -> str | None:
    """Return the agent's one managed wallet of this chain type, if there is one."""
    wallets = await call_suwappu("list_managed_wallets", client.agent.list_wallets())
    addresses = [
        wallet.address
        for wallet in wallets
        if (getattr(wallet, "chain_type", None) or "").lower() == chain_type
    ]
    return addresses[0] if len(addresses) == 1 else None


@tool("Get token prices")
async def get_prices(symbols: str, chain: str = "") -> str:
    """Get current USD prices and 24h changes. symbols may be comma-separated."""
    async with _get_client() as client:
        value = await call_suwappu(
            "get_prices",
            client.get_prices(symbols, chain or None),
        )
        return _as_tool_output(value)


@tool("Get swap quote")
async def get_quote(
    from_token: str,
    to_token: str,
    amount: float,
    chain: str = "",
    from_chain: str = "",
    to_chain: str = "",
    wallet_address: str = "",
    slippage: float | None = None,
) -> str:
    """Get a same-chain or cross-chain quote. This never moves funds.

    Pass wallet_address for a self-custody wallet. Without it the quote is bound to
    this agent's managed wallet. price_only=true in the result means no wallet was
    available: that quote is price information and can never be executed.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    if chain and (from_chain or to_chain):
        raise ValueError(
            "use chain for same-chain quotes or from_chain/to_chain for cross-chain quotes"
        )
    if bool(from_chain) != bool(to_chain):
        raise ValueError("cross-chain quotes require both from_chain and to_chain")
    if not chain and not (from_chain and to_chain):
        raise ValueError("provide chain or both from_chain and to_chain")

    async with _get_client() as client:
        source_chain = (from_chain or chain).strip().lower()
        wallet = wallet_address.strip() or await _managed_wallet_address(
            client, "solana" if source_chain in {"solana", "sol"} else "evm"
        )
        value = await call_suwappu(
            "get_quote",
            client.get_quote(
                from_token,
                to_token,
                amount,
                chain or None,
                wallet_address=wallet,
                from_chain=from_chain or None,
                to_chain=to_chain or None,
                slippage=slippage,
            ),
            validator=_validate_quote_response,
        )
        return _as_tool_output(
            {**_jsonable(value), "wallet_address": wallet, "price_only": wallet is None}
        )


@tool("Simulate swap")
async def simulate_swap(quote_id: str, wallet_address: str) -> str:
    """Dry-run a quote for a wallet. Never signs, broadcasts, or moves funds."""
    if not quote_id.strip() or not wallet_address.strip():
        raise ValueError("quote_id and wallet_address are required")
    async with _get_client() as client:
        value = await call_suwappu(
            "simulate_swap",
            client.simulate_swap(
                quote_id=quote_id.strip(),
                wallet_address=wallet_address.strip(),
            ),
        )
        output = _jsonable(value)
        # Solana simulations already report token amounts.
        if output.get("chain_type") != "solana":
            output["amounts_note"] = (
                f"expected_output.amount and min_output_after_slippage {_BASE_UNITS}"
            )
        return _as_tool_output(output)


@tool("Prepare unsigned swap")
async def prepare_swap(quote_id: str, wallet_address: str) -> str:
    """Build an unsigned self-custody transaction. Never signs or broadcasts."""
    if not quote_id.strip() or not wallet_address.strip():
        raise ValueError("quote_id and wallet_address are required")
    async with _get_client() as client:
        value = await call_suwappu(
            "prepare_swap",
            client.prepare_swap(
                quote_id=quote_id.strip(),
                wallet_address=wallet_address.strip(),
            ),
        )
        return _as_tool_output(
            {
                **value,
                "amounts_note": (
                    "amount_in, expected_amount_out and minimum_amount_out "
                    f"{_BASE_UNITS}"
                ),
            }
        )


@tool("Get portfolio")
async def get_portfolio(wallet_address: str, chain: str = "") -> str:
    """Get native-coin balances of this agent's own managed wallet.

    Other addresses are refused. ERC-20 and SPL tokens such as USDC are never
    listed, so a missing token or chain means unknown, not a zero balance.
    """
    if not wallet_address.strip():
        raise ValueError("wallet_address is required")
    async with _get_client() as client:
        value = await call_suwappu(
            "get_portfolio",
            client.get_portfolio(wallet_address.strip(), chain or None),
        )
        return _as_tool_output(
            {
                "balances": value,
                "coverage": "native coins only; anything not listed is unknown, not zero",
            }
        )


@tool("List chains")
async def list_chains() -> str:
    """List chains currently exposed by the Suwappu API."""
    async with _get_client() as client:
        return _as_tool_output(await call_suwappu("list_chains", client.list_chains()))


@tool("List tokens")
async def list_tokens(chain: str) -> str:
    """List available tokens on a specific chain."""
    if not chain.strip():
        raise ValueError("chain is required")
    async with _get_client() as client:
        return _as_tool_output(
            await call_suwappu("list_tokens", client.list_tokens(chain.strip()))
        )


@tool("List managed wallets")
async def list_managed_wallets() -> str:
    """List this agent's managed wallet addresses. This is read-only."""
    async with _get_client() as client:
        return _as_tool_output(
            await call_suwappu("list_managed_wallets", client.agent.list_wallets())
        )


@tool("Get managed swap history")
async def get_swap_history(status: str = "", limit: int = 20, offset: int = 0) -> str:
    """Read managed swap history for reconciliation. Never submits a transaction.

    status 'unknown', or 'failed' with a tx_hash, may have moved funds: a human must
    check it on-chain. Never propose repeating such a trade.
    """
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if offset < 0:
        raise ValueError("offset must be non-negative")
    async with _get_client() as client:
        value = await call_suwappu(
            "get_swap_history",
            _request(
                client,
                "GET",
                "/v1/agent/swaps",
                params={
                    "limit": str(limit),
                    "offset": str(offset),
                    **({"status": status.strip()} if status.strip() else {}),
                },
            ),
            validator=_validate_history_response,
        )
        return _as_tool_output(
            {
                "swaps": value["swaps"],
                "pagination": value.get("pagination"),
                "amounts_note": (
                    f"from_amount and to_amount {_BASE_UNITS}. to_amount is what was "
                    "quoted, not what was received"
                ),
            }
        )


def _validate_approval_id(value: str) -> str:
    approval_id = value.strip()
    if not approval_id or len(approval_id) > 64:
        raise ValueError("approval_id must be between 1 and 64 characters")
    return approval_id


async def _get_approval(client: Any, approval_id: str) -> dict[str, Any]:
    return await call_suwappu(
        "get_approval",
        _request(
            client,
            "GET",
            f"/v1/agent/approvals/{url_quote(approval_id, safe='')}",
        ),
        validator=_validate_approval_response,
    )


async def get_approval_status(approval_id: str) -> dict[str, Any]:
    """Read one deferred trade's approval. Never submits anything."""
    clean_approval_id = _validate_approval_id(approval_id)
    async with _get_client() as client:
        body = await _get_approval(client, clean_approval_id)
    return {
        "approval_id": clean_approval_id,
        "status": body["status"],
        "reason": body.get("reason"),
        "expires_at": body.get("expires_at"),
        "decided_at": body.get("decided_at"),
    }


def _simulation_refusal(simulation: Any) -> str:
    """Name the checks that failed or could not run, so the approver can act."""
    blocking = [
        f"{check.name} ({'could not be verified' if check.unverified else check.status}): "
        f"{check.detail}"
        for check in getattr(simulation, "checks", [])
        if check.status == "fail" or check.unverified
    ]
    return "; ".join(blocking or simulation.warnings) or "simulation rejected the quote"


async def execute_approved_managed_swap(
    *, quote_id: str, approved_intent_id: str, approval_id: str | None = None
) -> dict[str, Any]:
    """Execute one exact quote outside the CrewAI tool surface.

    The host supplies a durable intent id. The function re-simulates the quote
    against the agent's managed wallet before submission and forwards the same
    intent id as Suwappu's Idempotency-Key.

    If the organization policy defers the trade, this raises
    ManagedExecutionAwaitingApproval. Once that approval is approved, call again
    with its approval_id, the same intent id, and a fresh quote for the same terms.
    The quote is only simulated: Suwappu re-quotes the approved terms itself.
    """
    if os.environ.get("SUWAPPU_ALLOW_MANAGED_EXECUTION") != "1":
        raise RuntimeError(
            "Managed execution is disabled; set SUWAPPU_ALLOW_MANAGED_EXECUTION=1 "
            "only after the host has approved the exact quote"
        )

    clean_quote_id = quote_id.strip()
    if not clean_quote_id or len(clean_quote_id) > 256:
        raise ValueError("quote_id must be between 1 and 256 characters")
    intent_id = _validate_idempotency_key(approved_intent_id)
    clean_approval_id = (
        None if approval_id is None else _validate_approval_id(approval_id)
    )

    def outcome_unknown(**details: Any) -> ManagedExecutionOutcomeUnknown:
        return ManagedExecutionOutcomeUnknown(
            quote_id=clean_quote_id,
            approved_intent_id=intent_id,
            approval_id=clean_approval_id,
            **details,
        )

    def awaiting_approval(body: dict[str, Any]) -> ManagedExecutionAwaitingApproval:
        pending_id = body.get("approval_id") or clean_approval_id
        if not pending_id:
            raise outcome_unknown(detail="approval is pending but has no id")
        return ManagedExecutionAwaitingApproval(
            approved_intent_id=intent_id,
            approval_id=str(pending_id),
            expires_at=body.get("expires_at"),
            reason=body.get("reason"),
        )

    async with _get_client() as client:
        if clean_approval_id:
            approval = await _get_approval(client, clean_approval_id)
            if approval["status"] == "pending":
                raise awaiting_approval(approval)
            if approval["status"] == "consumed":
                raise outcome_unknown(detail="this approval was already submitted")
            if approval["status"] != "approved":
                raise RuntimeError(
                    f"Refusing managed execution: approval is {approval['status']}"
                )

        wallet_address = await _managed_wallet_address(client, "evm")
        if not wallet_address:
            raise RuntimeError(
                "Managed execution requires exactly one managed EVM wallet for this agent"
            )
        simulation = await call_suwappu(
            "simulate_swap",
            client.simulate_swap(
                quote_id=clean_quote_id,
                wallet_address=wallet_address,
            ),
        )
        if not simulation.would_execute:
            raise RuntimeError(
                f"Refusing managed execution: {_simulation_refusal(simulation)}"
            )

        try:
            result = await call_suwappu(
                "execute_managed_swap",
                _request(
                    client,
                    "POST",
                    "/v1/agent/swap/execute",
                    json=(
                        {"approval_id": clean_approval_id}
                        if clean_approval_id
                        else {"quote_id": clean_quote_id}
                    ),
                    headers={"Idempotency-Key": intent_id},
                ),
                validator=_validate_execution_response,
            )
        except SuwappuError as exc:
            if _is_unavailable(exc):
                raise ManagedExecutionUnavailable(
                    approved_intent_id=intent_id,
                    approval_id=clean_approval_id,
                    detail=_error_detail(exc) or "Suwappu is temporarily unavailable.",
                ) from exc
            if _was_not_executed(exc, resubmitting_approval=bool(clean_approval_id)):
                raise
            raise outcome_unknown(status=exc.status, detail=_error_detail(exc)) from exc
        except (SuwappuTransportError, SuwappuProtocolError) as exc:
            raise outcome_unknown() from exc

    if _is_pending_approval(result):
        raise awaiting_approval(result)
    # The API can answer with an earlier swap for the same intent id.
    tx_hash = result.get("tx_hash")
    if result["status"] in {"unknown", "failed"} or (
        result["status"] == "cancelled" and tx_hash
    ):
        raise outcome_unknown(
            swap_id=result["swap_id"],
            tx_hash=tx_hash,
            detail=f"swap status is {result['status']}",
        )
    if result["status"] == "cancelled":
        raise RuntimeError(
            f"Swap {result['swap_id']} for this intent is cancelled; it did not complete"
        )

    tracking = result.get("tracking")
    return {
        "state": "submitted",
        "approved_intent_id": intent_id,
        "approval_id": clean_approval_id,
        "wallet_address": wallet_address,
        "simulation": _jsonable(simulation),
        "execution": {
            "swap_id": result["swap_id"],
            "status": result["status"],
            "tx_hash": tx_hash,
            "poll_url": tracking.get("poll_url")
            if isinstance(tracking, dict)
            else None,
        },
    }

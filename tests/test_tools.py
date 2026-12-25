import asyncio
import json

import pytest
from suwappu import SuwappuError

from src.tools import suwappu_tools


class FakeModel:
    def __init__(self, **values):
        self.__dict__.update(values)

    def model_dump(self):
        return dict(self.__dict__)


class FakeClient:
    def __init__(
        self,
        *,
        would_execute=True,
        execute_error=None,
        execute_result=None,
        wallet_count=1,
        approval_status=None,
        history=None,
    ):
        self.agent = self
        self.would_execute = would_execute
        self.execute_error = execute_error
        self.execute_result = execute_result
        self.wallet_count = wallet_count
        self.approval_status = approval_status
        self.history = history
        self.executions = []
        self.simulations = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def list_wallets(self):
        return [FakeModel(address="So1ana", chain_type="solana")] + [
            FakeModel(address=f"0xmanaged{i}", chain_type="evm")
            for i in range(self.wallet_count)
        ]

    async def simulate_swap(self, *, quote_id, wallet_address):
        self.simulations.append((quote_id, wallet_address))
        return FakeModel(
            would_execute=self.would_execute,
            warnings=[] if self.would_execute else ["policy check failed"],
            quote_id=quote_id,
        )

    async def _request(self, method, path, *, params=None, json=None, headers=None):
        if (method, path) == ("GET", "/v1/agent/approvals/appr-1"):
            return {"approval_id": "appr-1", "status": self.approval_status}
        if (method, path) == ("GET", "/v1/agent/swaps"):
            return self.history
        assert (method, path) == ("POST", "/v1/agent/swap/execute")
        submitted = json.get("quote_id") or json["approval_id"]
        self.executions.append((submitted, headers["Idempotency-Key"]))
        if self.execute_error:
            raise self.execute_error
        if self.execute_result is not None:
            return self.execute_result
        return {
            "success": True,
            "swap_id": 4812,
            "status": "pending",
            "tx_hash": None,
        }


@pytest.mark.parametrize(
    "value",
    ["rebalance-2026-08-06-001", "acct_1:trade.9"],
)
def test_idempotency_key_accepts_durable_safe_ids(value):
    assert suwappu_tools._validate_idempotency_key(value) == value


@pytest.mark.parametrize("value", ["", "bad key", "x" * 65, "slash/not-allowed"])
def test_idempotency_key_rejects_unsafe_ids(value):
    with pytest.raises(ValueError):
        suwappu_tools._validate_idempotency_key(value)


def test_managed_execution_requires_host_environment_gate(monkeypatch):
    monkeypatch.delenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", raising=False)
    with pytest.raises(RuntimeError, match="disabled"):
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )


def test_managed_execution_resimulates_and_forwards_idempotency(monkeypatch):
    fake = FakeClient()
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    receipt = asyncio.run(
        suwappu_tools.execute_approved_managed_swap(
            quote_id="q_123", approved_intent_id="intent-123"
        )
    )

    assert fake.simulations == [("q_123", "0xmanaged0")]
    assert fake.executions == [("q_123", "intent-123")]
    assert receipt["execution"]["swap_id"] == 4812


def test_failed_simulation_never_calls_execution(monkeypatch):
    fake = FakeClient(would_execute=False)
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(RuntimeError, match="policy check failed"):
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert fake.executions == []


def test_transport_failure_is_reported_as_unknown_outcome(monkeypatch):
    fake = FakeClient(execute_error=ConnectionError("socket closed"))
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(
        suwappu_tools.ManagedExecutionOutcomeUnknown,
        match="outcome is unknown",
    ) as exc_info:
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert "same approved_intent_id" in str(exc_info.value)


def test_server_error_is_reported_as_unknown_outcome(monkeypatch):
    fake = FakeClient(execute_error=SuwappuError(503, "upstream unavailable"))
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(
        suwappu_tools.ManagedExecutionOutcomeUnknown,
        match="outcome is unknown",
    ) as exc_info:
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert exc_info.value.status == 503
    assert exc_info.value.approved_intent_id == "intent-123"


def test_http_408_is_reported_as_unknown_outcome(monkeypatch):
    fake = FakeClient(execute_error=SuwappuError(408, "request timeout"))
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(suwappu_tools.ManagedExecutionOutcomeUnknown) as exc_info:
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert exc_info.value.status == 408


def test_malformed_success_is_reported_as_unknown_outcome(monkeypatch):
    fake = FakeClient(
        execute_result={"success": True, "swap_id": 0, "status": "pending"}
    )
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(suwappu_tools.ManagedExecutionOutcomeUnknown) as exc_info:
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert exc_info.value.status is None


def test_known_client_rejection_is_not_reclassified(monkeypatch):
    rejection = SuwappuError(409, "quote expired")
    fake = FakeClient(execute_error=rejection)
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(SuwappuError) as exc_info:
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert exc_info.value is rejection


@pytest.mark.parametrize("wallet_count", [0, 2])
def test_managed_execution_requires_exactly_one_wallet(monkeypatch, wallet_count):
    fake = FakeClient(wallet_count=wallet_count)
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(RuntimeError, match="exactly one managed EVM wallet"):
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert fake.simulations == []
    assert fake.executions == []


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '{"error": "Validation Error", "error_code": "VALIDATION_ERROR"}',
            suwappu_tools.ManagedExecutionOutcomeUnknown,
        ),
        ('{"success": false, "error_code": "QUOTE_NOT_FOUND"}', SuwappuError),
    ],
)
def test_http_400_is_a_refusal_only_with_success_false(monkeypatch, body, expected):
    fake = FakeClient(execute_error=SuwappuError(400, body))
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(expected):
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )


def test_deferred_trade_keeps_its_approval_id_and_submits_once_approved(monkeypatch):
    fake = FakeClient(
        approval_status="approved",
        execute_result={"success": False, "status": "pending", "approval_id": "appr-1"},
    )
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(suwappu_tools.ManagedExecutionAwaitingApproval) as exc_info:
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123"
            )
        )
    assert exc_info.value.approval_id == "appr-1"

    fake.execute_result = None
    receipt = asyncio.run(
        suwappu_tools.execute_approved_managed_swap(
            quote_id="q_456", approved_intent_id="intent-123", approval_id="appr-1"
        )
    )
    assert receipt["state"] == "submitted"
    assert fake.executions == [("q_123", "intent-123"), ("appr-1", "intent-123")]


def test_consumed_approval_is_unknown_and_never_resubmitted(monkeypatch):
    fake = FakeClient(approval_status="consumed")
    monkeypatch.setenv("SUWAPPU_ALLOW_MANAGED_EXECUTION", "1")
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    with pytest.raises(suwappu_tools.ManagedExecutionOutcomeUnknown):
        asyncio.run(
            suwappu_tools.execute_approved_managed_swap(
                quote_id="q_123", approved_intent_id="intent-123", approval_id="appr-1"
            )
        )
    assert fake.executions == []


def test_swap_history_reads_swap_id_and_labels_amounts(monkeypatch):
    swap = {"swap_id": 1, "status": "completed", "from_amount": "100000000"}
    fake = FakeClient(history={"swaps": [swap]})
    monkeypatch.setattr(suwappu_tools, "_get_client", lambda: fake)

    output = json.loads(asyncio.run(suwappu_tools.get_swap_history.func()))
    assert output["swaps"] == [swap]
    assert "smallest unit" in output["amounts_note"]

"""Isolated transport for the opt-in EVM contracts service."""
from __future__ import annotations

import os
import re

import requests

from .api_contracts import api_path, validate_query, validate_request, validate_response
from .config import DEFAULT_TIMEOUT, evm_requested, pt_endpoint
from .contract_records import project
from .errors import AuthConfigurationError, DecentralisedArtMcpError, ValidationError


class ContractError(DecentralisedArtMcpError):
    code = "contract_error"


def _report_error(response, error, details):
    """Return local guidance. Never echo provider messages or a submitted API key."""
    reason = details.get("reason")
    wait = error.get("retry_after_seconds") if isinstance(error, dict) else None
    header = response.headers.get("Retry-After")
    if isinstance(header, str) and re.fullmatch(r"[0-9]{1,9}", header):
        wait = max(int(header), wait if type(wait) is int else 0)
    if type(wait) is int and 0 < wait < 1_000_000_000:
        details["retry_after_seconds"] = wait
    if reason in ("rpc_budget_exceeded", "rpc_quota_exceeded", "rpc_ledger_mismatch", "budget_required"):
        return "RPC access is paused. Use cached pages and check the budget with the operator before starting another job."
    if reason == "trace_reference_unavailable":
        return "Dual verification requires a second trace source. Check the configuration before starting another job."
    if reason == "trace_disagreement":
        return "The two trace reports disagree. Discard this result and investigate both sources before retrying."
    if reason == "job_result_evicted":
        return "The checked page expired. Read the cached scope and inspect its trace_verification."
    if reason == "not_indexed":
        return "No cached report matches these filters. With explicit RPC authorization use core.evm_demand_start."
    if reason == "job_not_found":
        return "Use the submitting credential. If the job expired, check core.evm_demand for a saved page."
    if reason == "stale_cursor":
        return "The snapshot changed. Restart the same query without cursor."
    if reason == "not_confirmed":
        return "Choose a confirmed block or wait for more confirmations."
    if reason in ("provider_disagreement", "trace_invalid", "evidence_conflict", "reorg"):
        return "Conflicting evidence. Discard the current traversal and check the anchor and providers."
    if reason in ("rpc_access_denied", "trace_unavailable", "rpc_method_unavailable"):
        return "Check upstream permissions and method support with the operator. Local reads remain available."
    if response.status_code in (401, 403):
        return "Verify the host project and credential. Reads require read access and jobs require follow access."
    if response.status_code == 413:
        return "Narrow the block interval or traversal depth. A smaller page alone may still exceed the work limit."
    if "retry_after_seconds" in details:
        return "Wait at least retry_after_seconds before trying again. Each new job may spend RPC units."
    return "Trace request failed. Check the filters and service configuration."


def configured() -> bool:
    if not evm_requested():
        return False
    if not all(os.getenv(name, "").strip() for name in ("DCN_CONTRACTS_URL", "DCN_CONTRACTS_API_KEY")):
        raise AuthConfigurationError("Incomplete EVM settings. Configure both the loopback service URL and API key.")
    test = os.getenv("DCN_EVM_TEST_ONLY", "").strip()
    if test and (test != "hardhat-31337"
                 or os.getenv("API_BASE") != "http://127.0.0.1:18787/chain"
                 or os.getenv("DCN_CONTRACTS_URL") != "http://127.0.0.1:18787/chain/contracts"
                 or any(os.getenv(k) != "31337" for k in ("DCN_PT_CHAIN_ID", "DCN_EVM_CHAIN_ID"))):
        raise AuthConfigurationError("Test mode requires both local origins and both explicit 31337 chain IDs.")
    if not re.fullmatch(r"https?://(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::[0-9]{1,5})?/chain/?", pt_endpoint()):
        raise AuthConfigurationError("Dual mode requires a local PT gateway.")
    return True


class ContractsClient:
    """No per-tool origin, credentials, RPC URL, fallback to production or redirects."""

    def __init__(self, timeout: float = DEFAULT_TIMEOUT):
        self.base_url = os.environ.get("DCN_CONTRACTS_URL", "").strip().rstrip("/")
        key = os.environ.get("DCN_CONTRACTS_API_KEY", "").strip()
        loopback = re.fullmatch(
            r"https?://(?:127[.]0[.]0[.]1|localhost|\[::1\])(?::([0-9]{1,5}))?/(?:chain/)?contracts",
            self.base_url,
        )
        if (not key or not loopback or
                (loopback[1] is not None and not 1 <= int(loopback[1]) <= 65535)):
            raise AuthConfigurationError(
                "Set DCN_CONTRACTS_URL (loopback HTTP(S) only, at /chain/contracts or /contracts) "
                "and DCN_CONTRACTS_API_KEY on the MCP host."
            )
        self.timeout = timeout
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update({"Accept": "application/json", "X-DCN-Contracts-Key": key, "X-DCN-Project": project()})

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def preflight(self, prepared: dict, retry: int | None):
        state = self.request("POST_contractStatus", {
            "id": prepared["id"], "chain_id": prepared["transaction"]["chain_id"], "preflight": True})
        if (state.get("preflight") is not True or state["id"] != prepared["id"]
                or state["proposal"] != prepared or state["chain_id"] != prepared["transaction"]["chain_id"]
                or (retry is None and state["status"] != "prepared")
                or (retry is not None and state["attempts"] != retry)):
            raise ContractError("The live proposal is no longer eligible for signing.")
        return state

    def request(self, operation: str, payload: dict, *, address: str | None = None) -> dict:
        chain = os.getenv("DCN_EVM_CHAIN_ID", "").strip()
        if chain and "chain_id" in payload and str(payload["chain_id"]) != chain:
            raise ValidationError("This host pins a different EVM network.")
        if address is not None and not re.fullmatch("0x[0-9a-fA-F]{40}", address):
            raise ValidationError("Invalid contract address.")
        path = api_path(operation, **({"address": address} if address is not None else {}))
        if not path.startswith("/contracts/"):
            raise ValidationError("Expected a contracts API path.")
        url = self.base_url + path[len("/contracts"):]
        method = operation.split("_", 1)[0]
        if method == "POST":
            validate_request(operation, payload)
            if operation == "POST_contractFollow":
                rules = payload["dependencies"]
                if len({rule["role"] for rule in rules}) != len(rules):
                    raise ValidationError("Follow requires unique dependency roles.")
            options = {"json": payload}
        else:
            validate_query(operation, payload)
            options = {"params": {key: str(value).lower() if isinstance(value, bool) else value
                                  for key, value in payload.items()}}
        try:
            response = self.session.request(method, url, timeout=self.timeout, allow_redirects=False, **options)
        except requests.RequestException as exc:
            if operation == "POST_contractDemand":
                raise ContractError("Job acceptance is unknown. Check core.evm_demand before authorizing a new job.",
                                    details={"operation": operation}) from exc
            raise ContractError("Contracts service unavailable.", details={"operation": operation}) from exc
        status = response.status_code
        if status not in range(200, 300):
            # Do not echo arbitrary text or an upstream copy of the signed transaction.
            try:
                error = response.json()
            except ValueError:
                error = {}
            code = error.get("code") if isinstance(error, dict) else None
            details = {"operation": operation, "status_code": status}
            key = self.session.headers["X-DCN-Contracts-Key"]
            if isinstance(code, str) and key not in code and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", code):
                details["reason"] = code
            handle = response.headers.get("X-DCN-Job-Id") or payload.get("job_id")
            if isinstance(handle, str) and key not in handle and re.fullmatch(r"[a-zA-Z0-9_-]{24}", handle):
                details["job_id"] = handle
            message = "Contracts request failed."
            if operation in ("GET_contractDemand", "POST_contractDemand") or payload.get("scope") == "demand":
                message = _report_error(response, error, details)
            if operation == "POST_contractCompile" and isinstance(error, dict):
                diagnostic = error.get("message")
                if isinstance(diagnostic, str):
                    details["compiler_diagnostic"] = diagnostic.replace(key, "[redacted]")[:1500]
            raise ContractError(message, details=details)
        try:
            data = response.json()
            validate_response(operation, data, status)
            if operation == "GET_contractCapabilities" and chain and str(data["chain_id"]) != chain:
                raise ValidationError("Unexpected capabilities network.")
            if operation in ("GET_contractDemand", "POST_contractDemand") or payload.get("scope") == "demand":
                if (status == 202) != ("job_id" in data):
                    raise ValidationError("Unexpected job state.")
                # Polling carries only job_id on the wire. Still enforce the host's network pin.
                expected = payload.get("chain_id", chain)
                if status == 200 and expected and str(data.get("chain_id")) != str(expected):
                    raise ValidationError("Unexpected trace network.")
        except (ValidationError, ValueError) as exc:
            raise ContractError("Malformed contracts response.", details={"operation": operation}) from exc
        return data

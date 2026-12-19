"""MCP tools for the EVM contracts API. Disabled without separate host credentials."""
from __future__ import annotations

import json

from eth_utils import keccak

from .. import contract_records as records
from ..api_contracts import input_schema, validate_request, validate_response
from ..context import context_from_params
from ..contract_intent import checked_transaction, wei
from ..contracts import ContractError, ContractsClient, configured
from ..errors import ValidationError
from ..schemas import boolean_schema, integer_schema, object_schema, string_schema
from .core import TIMEOUT_SCHEMA

CHAIN_ID = integer_schema(minimum=1, maximum=2**53 - 1)
ADDRESS = {"type": "string", "pattern": "^0x[0-9A-Fa-f]{40}$"}
LOCAL_ID = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
AMOUNT = {"type": "string", "pattern": "^(0|[1-9][0-9]*)$"}
ARTIFACT = {**LOCAL_ID, "description": "Local artifact_id from core.evm_compile. Supplies ABI and deployment bytecode."}
OUTPUT = {**boolean_schema(), "description": "Return large results inline instead of saving the full result locally."}


def _with_artifact(params: dict) -> dict:
    payload = dict(params)
    digest = payload.pop("artifact_id", None)
    if digest is not None:
        if "abi" in payload or "bytecode" in payload:
            raise ValidationError("Supply artifact_id or inline ABI and bytecode.")
        artifact = records.load("compiled", digest)
        payload["abi"] = artifact["abi"]
        if payload.get("kind") == "deploy":
            payload["bytecode"] = artifact["bytecode"]
    return payload


def _compact(result: dict, inline: bool) -> dict:
    size = len(json.dumps(result, ensure_ascii=False).encode())
    if inline or size < 16384:
        return result
    digest, path = records.save("results", result)
    summary = {k: v for k, v in result.items() if k in (
        "chain_id", "address", "to", "tx_hash", "status", "id", "block_hash", "block_number",
        "contract_address", "direction", "total", "truncated", "name", "code_hash", "owner",
        "tip", "tracked", "failed",
    )}
    counts = {k: len(v) for k, v in result.items() if isinstance(v, list)}
    return {**summary, "result_id": digest, "result_path": path, "list_lengths": counts, "saved": True}


def _compile(client, params):
    inline = params.pop("inline", False)
    result = client.request("POST_contractCompile", params)
    digest, path = records.save("compiled", result)
    metadata = {k: result[k] for k in ("artifact_hash", "compiler", "warnings", "source_hashes")}
    return {**(result if inline else metadata), "artifact_id": digest, "artifact_path": path,
            "abi_entries": len(result["abi"]), "bytecode_bytes": (len(result["bytecode"]) - 2) // 2}


def _prepare(client, params):
    inline = params.pop("inline", False)
    intent = _with_artifact(params)
    prepared = client.request("POST_contractPrepare", intent)
    tx = checked_transaction(intent, prepared)
    proposal_id, path = records.save("proposals", {
        "base_url": client.base_url, "intent": intent, "prepared": prepared,
    })
    summary = {**prepared, "transaction": dict(prepared["transaction"])}
    if not inline:
        summary["transaction"].pop("data")
    return {**summary, "proposal_id": proposal_id, "proposal_path": path, "kind": intent["kind"],
            "data_hash": "0x" + keccak(hexstr=tx["data"]).hex(), "data_bytes": (len(tx["data"]) - 2) // 2,
            "name_or_method": intent.get("name", intent.get("method"))}


def _same_transaction(result: dict, reference: dict) -> bool:
    return all(result[key].lower() == reference[key].lower() for key in ("id", "tx_hash"))


def _send(client, params):
    if params["approve"] is not True:
        raise ValidationError("Explicit approval of the transaction is required.")
    digest = params["proposal_id"]
    record = records.load("proposals", digest)
    intent, prepared = record["intent"], record["prepared"]
    if record["base_url"] != client.base_url or intent["chain_id"] != params["chain_id"]:
        raise ValidationError("Origin or chain changed. Prepare again.")
    if records.submitted(digest) is not None:
        raise ValidationError("Submission already recorded. Use core.evm_confirm with this proposal_id.")
    validate_request("POST_contractPrepare", intent)
    validate_response("POST_contractPrepare", prepared)
    tx = checked_transaction(intent, prepared)
    if (tx["maxFeePerGas"] > wei(params["max_fee_per_gas"], "max_fee_per_gas")
            or tx["value"] + tx["gas"] * tx["maxFeePerGas"] > wei(params["max_total_cost"], "max_total_cost")):
        raise ValidationError("Proposed transaction exceeds approved fee or total cost.")
    account = context_from_params({"account_id": params.get("account_id")}).account()
    if intent["from"].lower() != account.address.lower():
        raise ValidationError("The chosen local account is not the prepared sender.")
    signed = account.sign_transaction(tx)
    reference = {"id": prepared["id"], "tx_hash": "0x" + bytes(signed.hash).hex()}
    body = {"id": prepared["id"], "raw_tx": "0x" + bytes(signed.raw_transaction).hex()}
    # Ensure no schema error can strand a transaction with an unused recovery record.
    try:
        validate_request("POST_contractSend", body)
    except ValidationError as exc:
        # The schema validator's default error can include the signed bytes.
        raise ValidationError("Signed transaction does not match the relay format.") from exc
    if not records.claim(digest, reference):
        raise ValidationError("Another submission claimed this proposal. Use core.evm_confirm.")
    try:
        result = client.request("POST_contractSend", body)
        if not _same_transaction(result, reference):
            raise ContractError("The relay returned a different transaction.")
    except ContractError as exc:
        raise ContractError(
            "Submission outcome uncertain. Confirm this exact hash before preparing another transaction.",
            details={**exc.details, **reference, "proposal_id": digest},
        ) from exc
    return {**reference, "status": result["status"], "proposal_id": digest}


def _confirm(client, params):
    inline = params.pop("inline", False)
    if "proposal_id" in params:
        if len(params) != 1:
            raise ValidationError("Use either proposal_id or the id and tx_hash pair.")
        digest = params["proposal_id"]
        if records.load("proposals", digest)["base_url"] != client.base_url:
            raise ValidationError("The configured contracts service changed.")
        reference = records.submitted(digest)
        if reference is None:
            raise ValidationError("No recorded submission for this proposal.")
    else:
        reference = params
    result = client.request("POST_contractConfirm", reference)
    if not _same_transaction(result, reference):
        raise ContractError("Confirmation does not match the requested transaction.")
    return _compact(result, inline)


def _query(operation):
    def invoke(client, params):
        inline = params.pop("inline", False)
        # Detail and graph put the address in a path parameter. Follow and
        # watch require it in the JSON body and query string respectively.
        address = params.get("address")
        path_address = None
        if operation in ("GET_contractDeployment", "GET_contractDependencies"):
            path_address = params.pop("address")
        data = client.request(operation, _with_artifact(params), address=path_address)
        if "chain_id" in params and data.get("chain_id", params["chain_id"]) != params["chain_id"]:
            raise ContractError("The response belongs to a different chain.")
        if operation == "GET_contractDeployments":
            if any(item["chain_id"] != params["chain_id"] for item in data["items"]):
                raise ContractError("The catalogue returned a deployment on a different chain.")
        if operation == "GET_contractDependencies" and data["direction"] != params.get("direction", "out"):
            raise ContractError("The dependency direction does not match the request.")
        if address and data.get("address", "").lower() != address.lower():
            raise ContractError("The response belongs to a different deployment.")
        if "to" in params and data["to"].lower() != params["to"].lower():
            raise ContractError("The response belongs to a different contract.")
        return _compact(data, inline)
    return invoke


def register(registry) -> None:
    if not configured():
        return

    def tool(name, description, handler, properties, required=()):
        @registry.tool(
            namespace="core", name=f"evm_{name}", description=description,
            input_schema=object_schema({**properties, "timeout": TIMEOUT_SCHEMA},
                                       required=required, additional_properties=False),
        )
        def invoke(params):
            timeout = context_from_params(params).timeout
            with ContractsClient(timeout) as client:
                return handler(client, {k: v for k, v in params.items() if k != "timeout"})

    for name, operation, description in (
        ("health", "GET_contractHealth", "Check the configured EVM chain and available Solidity compilers."),
        ("deployments", "GET_contractDeployments", "Search registered EVM deployments by title or address."),
        ("deployment", "GET_contractDeployment", "Fetch a deployment, its ABI, code hash and declared dependency rules."),
        ("dependencies", "GET_contractDependencies",
         "Traverse dependencies (out) or dependents (in). Use at_block for historical views and history=true at depth 1 for changes."),
        ("follow", "POST_contractFollow",
         "Start monitoring an existing contract from an inclusive confirmed block. Supply its ABI and dynamic "
         "rules using a getter or event and field. Persists monitoring locally without signing or sending a transaction."),
        ("watch", "GET_contractWatch",
         "Read the dependency watcher's global tip. Supply address for per-role progress and failures."),
        ("call", "POST_contractCall",
         "Read or simulate a contract method without signing. Use method and optional abi or artifact_id, or supply only data for a raw call."),
    ):
        schema = input_schema(operation)
        properties = schema["properties"]
        required = list(schema.get("required", []))
        if name in ("deployment", "dependencies"):
            properties["address"] = ADDRESS
            required.append("address")
        if name == "call":
            properties["artifact_id"] = ARTIFACT
        if name != "health":
            properties["inline"] = OUTPUT
        tool(name, description, _query(operation), properties, required)
    compile_schema = input_schema("POST_contractCompile")
    tool("compile", "Compile a self-contained Solidity project on the configured service. Saves ABI and bytecode locally. "
         "Pass the returned artifact_id to core.evm_prepare or core.evm_call. No signing.",
         _compile, {**compile_schema["properties"], "inline": OUTPUT}, compile_schema["required"])
    deploy, write = input_schema("POST_contractPrepare")["oneOf"]
    tool("prepare", "Prepare an unsigned EIP-1559 transaction. For deploy supply name and artifact_id or abi plus bytecode. "
         "For write supply to and either data, or method with artifact_id or abi. Value is decimal wei. Review the saved proposal before sending.",
         _prepare, {**deploy["properties"], **write["properties"], "kind": {"type": "string", "enum": ["deploy", "write"]},
                    "artifact_id": ARTIFACT, "inline": {**boolean_schema(), "description": "Include full transaction data."}},
         ["kind", "chain_id", "from"])
    tool("send", "Sign an exact reviewed proposal locally and broadcast it once. Spends real funds. Requires explicit "
         "user approval and decimal wei caps including ETH value. Use core.evm_confirm after any uncertain result.",
         _send, {"proposal_id": LOCAL_ID, "chain_id": CHAIN_ID, "approve": {"type": "boolean", "enum": [True]},
                 "account_id": string_schema(min_length=1), "max_fee_per_gas": AMOUNT, "max_total_cost": AMOUNT},
         ["proposal_id", "chain_id", "approve", "max_fee_per_gas", "max_total_cost"])
    tool("confirm", "Check a submitted proposal_id or an externally broadcast pair of preparation id and tx_hash. "
         "Does not sign or send. Repeat while pending.",
         _confirm, {**input_schema("POST_contractConfirm")["properties"], "proposal_id": LOCAL_ID, "inline": OUTPUT})

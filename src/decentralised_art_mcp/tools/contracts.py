"""MCP tools for the EVM contracts API. Disabled without separate host credentials."""
from __future__ import annotations

import json
import secrets
from copy import deepcopy

from jsonschema import Draft202012Validator

from eth_utils import keccak

from .. import contract_records as records
from ..api_contracts import input_schema, validate_request, validate_response
from ..context import context_from_params
from ..contract_intent import checked_transaction, intended_data, wei
from ..contract_approval import authorize, check_sender
from ..contracts import ContractError, ContractsClient, configured
from ..errors import ValidationError
from ..schemas import boolean_schema, integer_schema, object_schema, string_schema
from . import demand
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
            payload["artifact_hash"] = artifact["artifact_hash"]
    return payload


def _compact(result: dict, inline: bool) -> dict:
    size = len(json.dumps(result, ensure_ascii=False).encode())
    if inline or size < 16384:
        return result
    digest, path = records.save("results", result)
    summary = {k: v for k, v in result.items() if k in (
        "chain_id", "address", "to", "tx_hash", "status", "id", "block_hash", "block_number",
        "contract_address", "direction", "total", "truncated", "name", "code_hash", "owner",
        "tip", "tracked", "failed", "kind", "from_block", "to_block", "coverage", "complete",
        "next_cursor", "indexed_through", "revision", "scanned_through", "stale", "gap_count",
        "mode", "intent_id", "trace_available", "receipt_only", "catalogue_status", "observation_status",
        "success", "tx_index", "simulated", "gas_used", "value", "block_timestamp",
        "scope", "evidence", "cache_coverage", "source", "cache_hit", "checked", "anchor_hash", "recorded_at",
        "trace_verification",
    )}
    if result.get("scope") == "demand" and isinstance(result.get("quality"), dict):
        quality = result["quality"]
        summary["quality_summary"] = {
            field: quality[field] for field in ("covered_blocks", "dual_blocks", "last_checked_at", "truncated")
        }
        summary["quality_summary"]["list_lengths"] = {k: len(v) for k, v in quality.items() if isinstance(v, list)}
    counts = {k: len(v) for k, v in result.items() if isinstance(v, list)}
    return {**summary, "result_id": digest, "result_path": path, "list_lengths": counts, "saved": True}


def _compile(client, params):
    inline = params.pop("inline", False)
    retain = params.pop("retain_inputs", False)
    result = client.request("POST_contractCompile", params)
    digest, path = records.save("compiled", result)
    metadata = {k: result[k] for k in ("artifact_hash", "compiler", "warnings", "source_hashes")}
    if "source_licenses" in result:
        metadata["source_licenses"] = result["source_licenses"]
    if retain:
        inputs_id, inputs_path = records.save("compiler-inputs", {
            "request": params, "artifact_id": digest, "artifact_hash": result["artifact_hash"],
            "compiler": result["compiler"],
        })
        metadata.update(inputs_id=inputs_id, inputs_path=inputs_path)
    return {**(result if inline else {}), **metadata, "artifact_id": digest, "artifact_path": path,
            "abi_entries": len(result["abi"]), "bytecode_bytes": (len(result["bytecode"]) - 2) // 2}


def _prepare(client, params):
    inline = params.pop("inline", False)
    intent = _with_artifact(params)
    generated = "idempotency_key" not in intent
    intent = {**intent}
    intent.setdefault("idempotency_key", secrets.token_hex(16))
    validate_request("POST_contractPrepare", intent)
    check_sender(intent["from"])
    intended_data(intent)  # Reject ambiguous signatures before consuming a nonce.
    marker = None
    request_id = None
    try:
        if generated:
            without_key = {k: v for k, v in intent.items() if k != "idempotency_key"}
            marker, intent["idempotency_key"] = records.begin_request(
                client.base_url, without_key, intent["idempotency_key"])
        request_id, _ = records.save("requests", {"base_url": client.base_url, "intent": intent})
        prepared = client.request("POST_contractPrepare", intent)
        tx = checked_transaction(intent, prepared)
        proposal_id, path = records.save("proposals", {
            "base_url": client.base_url, "intent": intent, "prepared": prepared,
        })
        if marker is not None:
            marker.unlink(missing_ok=True)
    except (ContractError, ValidationError) as exc:
        exc.details.update(idempotency_key=intent["idempotency_key"], request_id=request_id)
        raise
    except OSError as exc:
        raise ContractError(
            "Local storage unavailable. Recover by status or repeat prepare with this exact key.",
            details={"idempotency_key": intent["idempotency_key"], "request_id": request_id},
        ) from exc
    summary = {**prepared, "transaction": dict(prepared["transaction"])}
    if not inline:
        summary["transaction"].pop("data")
    return {**summary, "idempotency_key": intent["idempotency_key"], "request_id": request_id,
            "proposal_id": proposal_id, "proposal_path": path, "kind": intent["kind"],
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
    previous = records.submitted(digest)
    retry = params.get("retry_unknown")
    if retry is not None and not previous:
        raise ValidationError("Retry requires an existing submission record.")
    if previous is not None and retry is None:
        raise ValidationError("Submission already recorded. Use core.evm_confirm with this proposal_id.")
    validate_request("POST_contractPrepare", intent)
    validate_response("POST_contractPrepare", prepared)
    tx = checked_transaction(intent, prepared, retry=retry)
    if (tx["maxFeePerGas"] > wei(params["max_fee_per_gas"], "max_fee_per_gas")
            or tx["value"] + tx["gas"] * tx["maxFeePerGas"] > wei(params["max_total_cost"], "max_total_cost")):
        raise ValidationError("Proposed transaction exceeds approved fee or total cost.")
    authorize(digest, record, retry=retry)
    status = client.preflight(prepared, retry)
    if retry is not None:
        missing = status["status"] == "prepared"
        known = status["status"] == "unknown" and status.get("tx_hash") == previous["tx_hash"]
        if (not (known or missing) or status["attempts"] != retry or status["chain_id"] != intent["chain_id"]
                or status["proposal"] != prepared or status["id"] != previous["id"]
                or status.get("tx_hash") not in (None, previous["tx_hash"])):
            raise ValidationError("Status does not match the previous attempt.")
        if missing:
            checked_transaction(intent, prepared)  # No expired first submissions.
        elif not retry:
            raise ValidationError("Reconcile the latest submission before retrying.")
    account = context_from_params({"account_id": params.get("account_id")}).account()
    if intent["from"].lower() != account.address.lower():
        raise ValidationError("The chosen local account is not the prepared sender.")
    signed = account.sign_transaction(tx)
    reference = {"id": prepared["id"], "tx_hash": "0x" + bytes(signed.hash).hex()}
    body = {"id": prepared["id"], "raw_tx": "0x" + bytes(signed.raw_transaction).hex()}
    if retry is not None:
        if reference != previous:
            raise ValidationError("Retry must reproduce the exact submitted transaction.")
        if not missing:
            body["retry_unknown"] = retry
    # Ensure no schema error can strand a transaction with an unused recovery record.
    try:
        validate_request("POST_contractSend", body)
    except ValidationError as exc:
        # The schema validator's default error can include the signed bytes.
        raise ValidationError("Signed transaction does not match the relay format.") from exc
    if retry is None and not records.claim(digest, reference):
        raise ValidationError("Another submission claimed this proposal. Use core.evm_confirm.")
    try:
        result = client.request("POST_contractSend", body)
        if not _same_transaction(result, reference):
            raise ContractError("The relay returned a different transaction.")
    except ContractError as exc:
        if (retry is None and (exc.details.get("status_code"), exc.details.get("reason")) in {
                (409, "nonce_gap"), (503, "relay_disabled"), (503, "recovery_blocked"),
                (409, "insufficient_funds")}
                and records.release_nonce_gap(digest, reference)):
            raise ContractError(
                "Rejected before relay. Resolve the reported condition first, "
                "then explicitly retry the same unexpired proposal with approval.",
                details={**exc.details, "proposal_id": digest},
            ) from exc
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


def _check_observations(data, params, address):
    if data["coverage"]["chain_id"] != params["chain_id"]:
        raise ContractError("The coverage belongs to a different chain.")
    if data["kind"] != params.get("kind", "call"):
        raise ContractError("The observation filter does not match the request.")
    if params.get("strict") and not data["complete"]:
        raise ContractError("Incomplete coverage returned for a strict query.")
    if any(key in params and data[key] != params[key] for key in ("from_block", "to_block")):
        raise ContractError("The observed block range does not match the request.")
    endpoint = "from" if data["direction"] == "out" else "to"
    for item in data["items"]:
        record = item["frame"] if item["kind"] == "call" else item["access"]
        if (data["kind"] not in ("all", item["kind"])
                or not data["from_block"] <= item["block_number"] <= data["to_block"]
                or (record[endpoint] or "").lower() != address.lower()):
            raise ContractError("An observation falls outside the requested address, kind or block range.")


def _result(client, params):
    """Serve the exact saved bytes as character pages, without replay or a caller path."""
    value = records.load("results", params["result_id"])
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    offset = params.get("offset", 0)
    if offset > len(text):
        raise ValidationError("Result offset exceeds the length of the saved JSON.")
    end = min(len(text), offset + params.get("limit", 4096))
    return {"result_id": params["result_id"], "text": text[offset:end], "offset": offset,
            "characters": len(text), "next_offset": end if end < len(text) else None}


def _query(operation):
    def invoke(client, params):
        inline = params.pop("inline", False)
        address = params.get("address")
        path_address = None
        if operation in ("GET_contractDeployment", "GET_contractDependencies", "GET_contractObservations"):
            path_address = params.pop("address")
        if params.get("scope") == "demand" and operation in ("GET_contractDependencies", "GET_contractObservations"):
            return _compact(demand.graph_query(client, operation, path_address, params), inline)
        data = client.request(operation, _with_artifact(params), address=path_address)
        if "chain_id" in params and data.get("chain_id", params["chain_id"]) != params["chain_id"]:
            raise ContractError("The response belongs to a different chain.")
        if operation == "POST_contractStatus":
            if (data["id"] != data["proposal"]["id"]
                    or data["proposal"]["transaction"]["chain_id"] != params["chain_id"]
                    or ("id" in params and data["id"].lower() != params["id"].lower())):
                raise ContractError("Status does not match the proposal.")
        if params.get("strict") and data.get("complete") is not True:
            raise ContractError("Response lacks strict coverage.")
        if operation == "GET_contractCreations":
            if (data["coverage"]["chain_id"] != params["chain_id"]
                    or any((item.get(key) or "").lower() != params[key].lower()
                           for item in data["items"] for key in ("address", "creator") if key in params)
                    or any("used" in params and item.get("used") is not params["used"] for item in data["items"])):
                raise ContractError("Creation data does not match the requested filters.")
            if "selector" in params:
                scope = params.get("selector_scope", "any")
                for item in data["items"]:
                    created = (item.get("selector") or "").lower() == params["selector"].lower()
                    used = item.get("matched_usage") is True
                    if not ((scope != "usage" and created) or (scope != "creation" and used)):
                        raise ContractError("The selector does not match the requested operation.")
        if operation == "GET_contractDeployments":
            if any(item["chain_id"] != params["chain_id"] for item in data["items"]):
                raise ContractError("The catalogue returned a deployment on a different chain.")
        if operation in ("GET_contractDependencies", "GET_contractObservations"):
            if data.get("scope") == "demand":
                raise ContractError("The server returned a provider report for an index query.")
            if data["direction"] != params.get("direction", "out"):
                raise ContractError("The dependency direction does not match the request.")
        if operation == "GET_contractObservations":
            _check_observations(data, params, address)
        if operation == "GET_contractExecution" and data["tx_hash"].lower() != params["tx_hash"].lower():
            raise ContractError("The trace belongs to a different transaction.")
        if isinstance(params.get("block"), int) and params["block"] != data["block_number"]:
            raise ContractError("The response belongs to a different block.")
        if operation == "GET_contractExecution" and data.get("receipt_only", False) != params.get("receipt_only", False):
            raise ContractError("Unexpected execution evidence mode.")
        if operation == "POST_contractSimulate":
            root = data["frames"][0]
            if "intent_id" in params and (data.get("mode") != "prepared"
                    or (data.get("intent_id") or "").lower() != params["intent_id"].lower()):
                raise ContractError("Simulation belongs to a different proposal.")
            if (root["path"] or ("to" in params and (root["to"] or "").lower() != params["to"].lower())
                    or root["success"] != data["success"]
                    or ("from" in params and (root["from"] or "").lower() != params["from"].lower())
                    or ("data" in params and params["data"].lower() != data["data"].lower())):
                raise ContractError("The simulation trace does not match the request or result.")
        if address and operation != "GET_contractCreations" and data.get("address", "").lower() != address.lower():
            raise ContractError("The response belongs to a different deployment.")
        if "to" in params and (data["to"] or "").lower() != params["to"].lower():
            raise ContractError("The response belongs to a different contract.")
        return _compact(data, inline)
    return invoke


def _variants(form: dict, artifact: bool = False) -> list:
    """Preserve each exact HTTP alternative and advertise the local artifact equivalent."""
    items = [deepcopy(form)]
    if not artifact:
        return items
    variant = deepcopy(form)
    properties = variant["properties"]
    for field in ("abi", "bytecode", "artifact_hash", "data"):
        properties.pop(field, None)
    properties["artifact_id"] = ARTIFACT
    required = [k for k in variant.get("required", []) if k not in ("abi", "bytecode")]
    if "method" in properties:
        variant.pop("oneOf", None)
        required.append("method")
    variant["required"] = [*required, "artifact_id"]
    return items + [variant]


def register(registry, *, include_optional=False) -> None:
    if not include_optional and not configured():
        return

    def tool(name, description, handler, properties, required=(), variants=()):
        schema = object_schema({**properties, "timeout": TIMEOUT_SCHEMA},
                               required=required, additional_properties=False)
        if variants:
            for variant in variants:
                for key in ("timeout", "inline"):
                    if key in schema["properties"]:
                        variant["properties"][key] = schema["properties"][key]
            schema["oneOf"] = variants
        validator = Draft202012Validator(schema)
        @registry.tool(
            namespace="core", name=f"evm_{name}", description=description,
            input_schema=schema,
        )
        def invoke(params):
            if not validator.is_valid(params):
                raise ValidationError(f"Invalid parameter combination for core.evm_{name}. Check the tool schema.")
            timeout = context_from_params(params).timeout
            with ContractsClient(timeout) as client:
                return handler(client, {k: v for k, v in params.items() if k != "timeout"})

    demand.register(tool, _compact, OUTPUT)
    for name, operation, description in (
        ("capabilities", "GET_contractCapabilities",
         "Check local permissions, job limits, configured trace reference and graph quality support without RPC."),
        ("ready", "GET_contractReady", "Actively probe readiness and capabilities. May spend RPC units. A successful response may report ready=false."),
        ("metrics", "GET_contractMetrics", "Read service metrics when authorized."),
        ("status", "POST_contractStatus", "Recover the recorded proposal by chain_id and either id or idempotency_key. Does not relay."),
        ("update_watch", "POST_contractUpdateWatch", "Disable, replace or reanchor a role. Supply expected_version and expected_hash from watch."),
        ("creations", "GET_contractCreations", "Search observed creations including external factories. Check coverage and rollback."),
        ("health", "GET_contractHealth", "Check the configured EVM chain and available Solidity compilers."),
        ("deployments", "GET_contractDeployments", "Search registered deployments by name or address, canonical method or ABI input types, provenance or indexed usage."),
        ("deployment", "GET_contractDeployment", "Fetch a deployment, its ABI, code hash and declared dependency rules."),
        ("dependencies", "GET_contractDependencies",
         "Traverse configured dependencies (out) or dependents (in). Use at_block for history. "
         "For offline reported calls use scope=demand with from_block and to_block, depth 1–8, limit and cursor. "
         "Add quality=true for coverage, freshness, static references, proxy samples and source licenses. "
         "Match evidence_id across traces and edges. Reports are always partial."),
        ("follow", "POST_contractFollow",
         "Start monitoring an existing contract from an inclusive confirmed block. Supply its ABI and dynamic "
         "rules using a getter or event and field. Persists monitoring locally without signing or sending a transaction."),
        ("watch", "GET_contractWatch",
         "Read the dependency watcher's global tip. Supply address for per-role progress and failures."),
        ("discover", "POST_contractDiscover",
         "Inspect runtime code, proxy settings and address getters at a block. Supply optional abi or artifact_id. "
         "Findings are candidates. Use observations to check actual calls."),
        ("index", "POST_contractIndex",
         "Advance the local historical index by up to max_blocks (1–128). Check complete, stale, gap_count, indexed_through "
         "and failed_block. Writes only index data and spends no gas."),
        ("index_status", "GET_contractIndexStatus",
         "Read the contiguous transaction trace coverage and any blocking failure on this chain."),
        ("execution", "GET_contractExecution",
         "Read an indexed transaction by tx_hash, including nested call frames, attempts and state accesses."),
        ("observations", "GET_contractObservations",
         "Find indexed calls or state accesses involving address. Use direction in for incoming, kind all "
         "for both types, and strict to reject incomplete block coverage. Page with limit and cursor. "
         "For cached provider calls only set scope=demand with from_block and to_block. Omit strict and offset."),
        ("simulate", "POST_contractSimulate",
         "Trace a hypothetical call with frames, accesses, success and gas used. Supply a method with optional "
         "abi or artifact_id, raw data, or intent_id for a prepared transaction. Review the simulation assumptions."),
        ("call", "POST_contractCall",
         "Read or simulate a contract method without signing. Use method and optional abi or artifact_id, or supply only data for a raw call."),
    ):
        schema = input_schema(operation)
        forms = schema["oneOf"] if name == "simulate" else [schema]
        properties = {k: v for form in forms for k, v in form["properties"].items()}
        variants = []
        if name in ("call", "simulate", "discover", "status", "update_watch"):
            for form in forms:
                variants.extend(_variants(form, "abi" in form["properties"]))
        required = ["chain_id"] if name == "simulate" else list(schema.get("required", []))
        if name in ("deployment", "dependencies", "observations"):
            properties["address"] = ADDRESS
            required.append("address")
        if name in ("dependencies", "observations"):
            variants = demand.graph_variants({**schema, "properties": properties, "required": required},
                                             name == "dependencies")
        if name in ("call", "simulate", "discover"):
            properties["artifact_id"] = ARTIFACT
        if name not in ("health", "index", "index_status"):
            properties["inline"] = OUTPUT
        tool(name, description, _query(operation), properties, required, variants)
    tool("result", "Read a character page of saved result JSON by result_id. Concatenate text until next_offset is null.",
         _result, {"result_id": LOCAL_ID, "offset": integer_schema(minimum=0),
                   "limit": integer_schema(minimum=1, maximum=16384)}, ["result_id"])
    compile_schema = input_schema("POST_contractCompile")
    tool("compile", "Compile a self-contained Solidity project on the configured service. Saves ABI and bytecode locally. "
         "Pass the returned artifact_id to core.evm_prepare or core.evm_call. No signing.",
         _compile, {**compile_schema["properties"], "inline": OUTPUT, "retain_inputs": boolean_schema()}, compile_schema["required"])
    deploy, write = input_schema("POST_contractPrepare")["oneOf"]
    tool("prepare", "Prepare an unsigned EIP-1559 transaction and reserve its local nonce. For deploy supply name and artifact_id or abi plus bytecode. "
         "Reuse idempotency_key only for an identical retry. For write supply to and either data, or method with artifact_id or abi. Value is decimal wei. Review the saved proposal before sending.",
         _prepare, {**deploy["properties"], **write["properties"], "kind": {"type": "string", "enum": ["deploy", "write"]},
                    "artifact_id": ARTIFACT, "inline": {**boolean_schema(), "description": "Include full transaction data."}},
         ["kind", "chain_id", "from"], _variants(deploy, True) + _variants(write, True))
    tool("send", "Sign an exact reviewed proposal locally and broadcast it once. Spends real funds. Requires explicit "
         "independent host approval and decimal wei caps including ETH value. Use core.evm_confirm after any uncertain result.",
         _send, {"proposal_id": LOCAL_ID, "chain_id": CHAIN_ID, "approve": {"type": "boolean", "enum": [True]},
                 "retry_unknown": {**integer_schema(minimum=0), "description": "Explicit recovery only. Exact status.attempts and an independent retry approval required."}, "account_id": string_schema(min_length=1), "max_fee_per_gas": AMOUNT, "max_total_cost": AMOUNT},
         ["proposal_id", "chain_id", "approve", "max_fee_per_gas", "max_total_cost"])
    confirm = input_schema("POST_contractConfirm")
    tool("confirm", "Check a submitted proposal_id or an externally broadcast pair of preparation id and tx_hash. "
         "Does not sign or send. Repeat while pending.",
         _confirm, {**confirm["properties"], "proposal_id": LOCAL_ID, "inline": OUTPUT},
         variants=[confirm, object_schema({"proposal_id": LOCAL_ID}, required=["proposal_id"], additional_properties=False)])

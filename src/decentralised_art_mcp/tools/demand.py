"""Bounded provider reports. Cache reads and polling never enqueue a job."""
from __future__ import annotations

from copy import deepcopy

from ..api_contracts import input_schema
from ..contracts import ContractError
from ..errors import ValidationError


def _bounds(params):
    first = params.get("height", params.get("from_block"))
    last = params.get("height", params.get("to_block"))
    if first is None or last is None or not 0 <= last - first < 2048:
        raise ValidationError("Choose one height or an inclusive range of 1–2048 blocks.")
    if params.get("method") == "trace_block" and first != last:
        raise ValidationError("trace_block requires one block. For a range supply an address and trace_filter.")
    return first, last


def _records(data, params, *, graph=False):
    first, last = data["from_block"], data["to_block"]
    if not 0 <= last - first < 2048:
        raise ContractError("The reported block interval exceeds demand bounds.")
    if "job_id" not in params and (first, last) != _bounds(params):
        raise ContractError("The reported block interval differs from the request.")
    if data["next_cursor"] is not None and (not 1 <= len(data["next_cursor"]) <= 512
                                            or data["next_cursor"] == params.get("cursor")):
        raise ContractError("The server did not advance the trace cursor. Restart pagination.")
    rows = data["edges" if graph else "items"]
    if "limit" in params and len(rows) > params["limit"]:
        raise ContractError("The report exceeds the requested page size.")
    seen = set()
    for row in rows:
        identity = row["evidence_id"].lower()
        if identity in seen:
            raise ContractError("The same evidence appears twice in one page.")
        seen.add(identity)
        height = row["block_number" if graph else "height"]
        if not first <= height <= last:
            raise ContractError("Trace outside the reported interval.")
        if graph and (row["depth"] > params.get("depth", 1)
                      or (row["depth"] == 1) != (row["parent_evidence_id"] is None)):
            raise ContractError("Graph hop or parent does not match the traversal.")
        if row["trace_depth" if graph else "depth"] != len(row["trace_address"]):
            raise ContractError("The trace depth disagrees with its path.")
        if "address" in params and (not graph or row["depth"] == 1):
            endpoint = "from" if params.get("direction", "in") == "out" else "to"
            if (row[endpoint] or "").lower() != params["address"].lower():
                raise ContractError("Trace outside the requested address or direction.")
        if "tx_hash" in params and row["tx_hash"].lower() != params["tx_hash"].lower():
            raise ContractError("Trace outside the requested transaction.")
        if "anchor_hash" in data and height == last and row["hash"].lower() != data["anchor_hash"].lower():
            raise ContractError("Trace hash disagrees with the report anchor.")


def report(client, params):
    """GET can fetch a cached scope or the result of a previously authorized job."""
    start = params.pop("allow_rpc", False)
    poll = "job_id" in params
    if not poll:
        _bounds(params)
    operation = "POST_contractDemand" if start else "GET_contractDemand"
    data = client.request(operation, {**params, "async": True} if start else params)
    if "job_id" in data:
        if not (start or poll) or (poll and data["job_id"] != params["job_id"]):
            raise ContractError("Unexpected job ID in the demand response.")
        return {key: data[key] for key in ("job_id", "state", "retry_after_seconds")}
    if start and params.get("verify_traces") and data.get("trace_verification") != "dual":
        raise ContractError("The checked report lacks dual verification.")
    if data["checked"] != (start or poll) or (not (start or poll) and not data["cache_hit"]):
        raise ContractError("Unexpected cache or chain verification status.")
    if (("method" in params and data["source"] != params["method"])
            or (data["source"] == "trace_block" and data["from_block"] != data["to_block"])
            or (not poll and data["source"] == "trace_filter" and "address" not in params)):
        raise ContractError("The response uses a different trace method.")
    _records(data, params)
    return data


def graph_variants(schema, dependencies):
    """Keep the original graph and execution queries distinct from provider reports."""
    regular, cached = deepcopy(schema), deepcopy(schema)
    regular["properties"].pop("scope")
    if dependencies:
        for key in ("from_block", "to_block", "quality"):
            regular["properties"].pop(key)
    for key in (("at_block", "history", "strict") if dependencies else ("offset", "strict")):
        cached["properties"].pop(key)
    if not dependencies:
        cached["properties"]["kind"] = {"type": "string", "enum": ["call"]}
    cached["required"] += ["scope", "from_block", "to_block"]
    cached["properties"]["cursor"]["maxLength"] = 512
    return [regular, cached]


def _quality(data, address):
    quality = data.get("quality")
    first, last = data["from_block"], data["to_block"]
    if (not quality or (quality["from_block"], quality["to_block"]) != (first, last)
            or quality["dual_blocks"] > quality["covered_blocks"]
            or any(row.get("trace_verification") not in ("single", "dual") for row in data["edges"])):
        raise ContractError("Missing or inconsistent trace verification.")
    end = first - 1
    missing = 0
    for gap in quality["missing_ranges"]:
        if not end < gap["from_block"] <= gap["to_block"] <= last:
            raise ContractError("Overlapping or invalid missing block intervals.")
        missing += gap["to_block"] - gap["from_block"] + 1
        end = gap["to_block"]
    coverage = "none" if not quality["covered_blocks"] else "partial" if missing else "covered"
    if missing + quality["covered_blocks"] != last - first + 1 or data["cache_coverage"] != coverage:
        raise ContractError("Inconsistent report coverage.")
    for sample in quality["proxy_history"]:
        if (sample["address"].lower() != address.lower() or not first <= sample["block_number"] <= last):
            raise ContractError("Proxy sample outside requested address or range.")
    endpoint = "from" if data["direction"] == "out" else "to"
    if any(edge[endpoint].lower() != address.lower() for edge in quality["static_edges"]):
        raise ContractError("Static edge outside requested root or direction.")


def graph_query(client, operation, address, params):
    _bounds(params)
    # Graph endpoints default to outgoing edges. The raw report tool defaults to incoming.
    params.setdefault("direction", "out")
    data = client.request(operation, params, address=address)
    if (data.get("scope") != "demand" or data["address"].lower() != address.lower()
            or data["direction"] != params["direction"] or data.get("complete") is not False
            or ("depth" in data and data["depth"] != params.get("depth", 1))
            or data.get("evidence") != "provider_reported" or "cache_coverage" not in data):
        raise ContractError("Expected locally retained reports for the requested address and direction.")
    _records(data, dict(params, address=address), graph=operation == "GET_contractDependencies")
    if params.get("quality"):
        _quality(data, address)
    return data


def register(tool, compact, output):
    request = input_schema("POST_contractDemand")
    query = input_schema("GET_contractDemand")["properties"]

    def invoke(client, params):
        inline = params.pop("inline", False)
        return compact(report(client, params), inline)

    for start in (False, True):
        form = deepcopy(request)
        props = form["properties"]
        props.pop("async")
        if start:
            props["allow_rpc"] = {"type": "boolean", "enum": [True],
                                  "description": "Explicitly authorize spending the configured RPC budget."}
            form["required"].append("allow_rpc")
            name = "demand_start"
            description = (
                "Only with explicit authorization, start a metered trace job. Requires follow access. "
                "Even a cache hit checks the anchor and consumes RPC units. The limit controls page size only. "
                "Use verify_traces=true to require two matching sources and proxy_address to sample at the end block. "
                "Poll core.evm_demand_status after retry_after_seconds. No signing or transaction submission."
            )
        else:
            for key in set(props) - query.keys():
                props.pop(key)
            props["cursor"] = query["cursor"]
            name = "demand"
            description = (
                "Read cached provider traces without RPC. Supply height or an inclusive range of 1–2048 blocks "
                "with address. Direction defaults to in. Supply next_cursor as cursor with unchanged filters. "
                "A miss never triggers a fetch. Reports may be stale and cannot prove absence."
            )
        tool(name, description, invoke, {**props, "inline": output}, form["required"], [form])
    tool("demand_status",
         "Check an authorized trace job once using the same credential. If queued or running, wait "
         "retry_after_seconds before polling again. Page the checked result using core.evm_demand.",
         invoke, {"job_id": query["job_id"], "inline": output}, ["job_id"])

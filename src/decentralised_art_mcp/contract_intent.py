"""Reconstruct user intent from the ABI before signing any EVM transaction."""
from __future__ import annotations

import re
import time

from eth_abi import encode
from eth_abi.exceptions import EncodingError
from eth_utils import keccak, to_checksum_address
from eth_utils.abi import abi_to_signature, collapse_if_tuple

from .errors import ValidationError


def wei(value: str, field: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"0|[1-9][0-9]{0,77}", value):
        raise ValidationError(f"{field} must be a nonnegative decimal wei string.")
    amount = int(value)
    if amount >= 2**256:
        raise ValidationError(f"{field} exceeds uint256.")
    return amount


def _abi_value(param: dict, value):
    """JSON equivalents of solc bytes, integers, tuples and nested arrays."""
    kind = param["type"]
    if kind.split("[", 1)[0] in {"uint", "int", "fixed", "ufixed", "byte"}:
        raise ValidationError("Use canonical ABI types such as uint256, int256 and bytes1.")
    if kind.endswith("]"):
        if not isinstance(value, list):
            raise ValidationError("Expected an array argument.")
        item = {**param, "type": kind.rsplit("[", 1)[0]}
        return [_abi_value(item, v) for v in value]
    if kind == "tuple":
        parts = param["components"]
        if isinstance(value, dict):
            names = [p.get("name") for p in parts]
            if not all(names) or len(set(names)) != len(names) or set(value) != set(names):
                raise ValidationError("Tuple fields do not match the ABI. Use a positional list for unnamed components.")
            value = [value[name] for name in names]
        if not isinstance(value, list) or len(value) != len(parts):
            raise ValidationError("Tuple size does not match the ABI.")
        return tuple(_abi_value(p, v) for p, v in zip(parts, value))
    if kind.startswith("bytes") or kind == "function":
        if not isinstance(value, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})*", value):
            raise ValidationError("Bytes arguments require even-length prefixed hex.")
        return bytes.fromhex(value[2:])
    if re.fullmatch(r"u?int[0-9]*", kind) and isinstance(value, str):
        if re.fullmatch(r"0x[0-9a-fA-F]+", value):
            return int(value, 16)
        if re.fullmatch(r"-?[0-9]+", value):
            return int(value)
    return value


def intended_data(intent: dict) -> str:
    """Computes constructor code or selector + calldata from client-provided inputs."""
    try:
        if intent["kind"] == "deploy":
            matches = [f for f in intent["abi"] if f["type"] == "constructor"]
            if len(matches) > 1:
                raise ValidationError("Multiple constructors in ABI.")
            inputs = matches[0]["inputs"] if matches else []
            prefix = intent["bytecode"]
            if not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", prefix):
                raise ValidationError("An EVM deployment requires nonempty creation bytecode.")
        elif intent["kind"] == "write":
            if "data" in intent:
                return intent["data"].lower()
            matches = [f for f in intent["abi"] if f["type"] == "function" and
                       intent["method"] in (f["name"], abi_to_signature(f))]
            if len(matches) != 1:
                raise ValidationError("Use an unambiguous method or a canonical signature from the ABI.")
            inputs = matches[0]["inputs"]
            prefix = "0x" + keccak(text=abi_to_signature(matches[0]))[:4].hex()
        else:
            raise ValidationError("Expected deploy or write.")
        if any(re.search(r"(?<![a-zA-Z0-9_])(?:uint|int|fixed|ufixed|byte)(?![a-zA-Z0-9_])",
                         collapse_if_tuple(item)) for item in inputs):
            raise ValidationError("Use canonical ABI argument types.")
        args = intent.get("args", [])
        if len(inputs) != len(args):
            raise ValidationError("Argument count does not match the ABI.")
        values = [_abi_value(param, value) for param, value in zip(inputs, args)]
        return prefix.lower() + encode([collapse_if_tuple(param) for param in inputs], values).hex()
    except (TypeError, KeyError, ValueError, EncodingError, AttributeError, IndexError, OverflowError) as exc:
        raise ValidationError("Cannot reproduce the transaction data from this ABI and arguments.") from exc


def checked_transaction(intent: dict, proposal: dict, *, retry: int | None = None) -> dict:
    """Return only the validated EIP-1559 fields that should be signed."""
    tx = proposal["transaction"]
    if retry is None and proposal["expires_at"] <= time.time():
        raise ValidationError("Preparation expired. Prepare a new transaction.")
    if tx["type"] != 2 or tx["chain_id"] != intent["chain_id"]:
        raise ValidationError("Transaction chain or type mismatch.")
    if type(tx["nonce"]) is not int or not 0 <= tx["nonce"] < 2**64 - 1:
        raise ValidationError("Invalid transaction nonce.")
    if tx["from"].lower() != intent["from"].lower():
        raise ValidationError("Transaction sender mismatch.")
    expected_to = intent["to"].lower() if intent["kind"] == "write" else None
    if (tx["to"].lower() if tx["to"] is not None else None) != expected_to:
        raise ValidationError("Transaction destination mismatch.")
    if len(tx["data"]) > 2 + 2 * 128 * 1024:
        raise ValidationError("Prepared transaction data exceeds the 128 KiB service limit.")
    if tx["data"].lower() != intended_data(intent):
        raise ValidationError("Transaction data differs from the requested call.")
    value = wei(tx["value"], "value")
    if value != wei(intent.get("value", "0"), "requested value"):
        raise ValidationError("Transaction ETH value mismatch.")
    gas = wei(tx["gas_limit"], "gas_limit")
    fee = wei(tx["max_fee_per_gas"], "max_fee_per_gas")
    tip = wei(tx["max_priority_fee_per_gas"], "max_priority_fee_per_gas")
    if gas <= 0 or tip > fee or gas * fee + value != wei(proposal["max_cost"], "max_cost"):
        raise ValidationError("Invalid gas or cost estimate.")
    fields = {
        "type": 2, "chainId": tx["chain_id"], "data": tx["data"], "nonce": tx["nonce"],
        "value": value, "gas": gas, "maxFeePerGas": fee, "maxPriorityFeePerGas": tip,
    }
    if expected_to:
        fields["to"] = to_checksum_address(expected_to)
    return fields

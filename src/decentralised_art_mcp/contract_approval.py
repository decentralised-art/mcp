"""Independent, offline authorization of one exact EVM proposal.

The MCP registry exposes no command that creates approvals. A host operator uses a
separate signer and imports its personal_sign signature outside the agent session.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak

from . import contract_records as records
from .api_contracts import validate_request, validate_response
from .contract_intent import checked_transaction
from .errors import ValidationError


def _address(setting: str) -> str:
    value = os.getenv(setting, "").strip().lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", value) or int(value, 16) == 0:
        raise ValidationError(f"Configure a nonzero public address in {setting} on the host.")
    return value


def check_sender(address: str) -> None:
    if os.getenv("DCN_EVM_SENDER", "").strip() and _address("DCN_EVM_SENDER") != address.lower():
        raise ValidationError("This host reserves a different sender for EVM operations.")


def pt_signer(account):
    for setting in ("DCN_EVM_SENDER", "DCN_EVM_APPROVER"):
        if os.getenv(setting, "").strip() and _address(setting) == account.address.lower():
            raise ValidationError("Use a separate PT account. This address is reserved for EVM operations.")
    return account


def message(digest: str, record: dict, *, retry: int | None = None) -> str:
    """Every field comes from validated local bytes, never from tool-supplied caps."""
    intent, prepared = record["intent"], record["prepared"]
    validate_request("POST_contractPrepare", intent)
    validate_response("POST_contractPrepare", prepared)
    tx = checked_transaction(intent, prepared, retry=retry)
    if record["base_url"] != os.getenv("DCN_CONTRACTS_URL", "").strip().rstrip("/"):
        raise ValidationError("Approval origin differs from the configured EVM service.")
    sender = _address("DCN_EVM_SENDER")
    if sender != intent["from"].lower() or sender == _address("DCN_EVM_APPROVER"):
        raise ValidationError("A dedicated sender and a separate approval wallet are required.")
    details = {
        "project": records.project(), "origin": record["base_url"], "proposal_id": digest,
        "id": prepared["id"], "chain_id": tx["chainId"], "nonce": tx["nonce"], "from": sender,
        "to": tx.get("to"), "kind": intent["kind"], "method": intent.get("method"),
        "value_wei": str(tx["value"]), "gas_limit": str(tx["gas"]),
        "max_fee_per_gas_wei": str(tx["maxFeePerGas"]),
        "max_priority_fee_per_gas_wei": str(tx["maxPriorityFeePerGas"]),
        "max_total_wei": prepared["max_cost"], "expires_at_unix": prepared["expires_at"],
        "data_hash": "0x" + keccak(hexstr=tx["data"]).hex(),
    }
    if retry is not None:
        previous = records.submitted(digest)
        if not previous or previous["id"] != prepared["id"] or retry < 0:
            raise ValidationError("An existing submission and attempt number are required.")
        details.update(retry_unknown=retry, tx_hash=previous["tx_hash"], allow_expired_retry=retry > 0)
    return "DCN EVM approval v1\n" + json.dumps(details, sort_keys=True, ensure_ascii=True, indent=2)


def _verify(text: str, signature: str) -> None:
    if not re.fullmatch(r"0x[a-fA-F0-9]{130}", signature):
        raise ValidationError("Expected an approval signature from the independent wallet.")
    try:
        signer = Account.recover_message(encode_defunct(text=text), signature=signature)
    except Exception as exc:
        raise ValidationError("Malformed approval signature.") from exc
    if signer.lower() != _address("DCN_EVM_APPROVER"):
        raise ValidationError("Independent approval does not match this proposal.")


def authorize(digest: str, record: dict, *, retry: int | None = None) -> None:
    if (os.getenv("DCN_EVM_TEST_ONLY") == "hardhat-31337"
            and record["intent"]["chain_id"] == 31337
            and record["base_url"] == "http://127.0.0.1:18787/chain/contracts"
            and os.getenv("API_BASE") == "http://127.0.0.1:18787/chain"
            and not any(os.getenv(k) for k in ("PRIVATE_KEY", "DCN_EVM_SENDER", "DCN_EVM_APPROVER"))):
        return
    text = message(digest, record, retry=retry)
    try:
        signature = records.approval_path(digest).read_text(encoding="ascii").strip()
    except OSError as exc:
        raise ValidationError("Independent approval missing or revoked. Ask the host operator to approve this exact proposal.") from exc
    _verify(text, signature)


def main() -> None:
    parser = argparse.ArgumentParser(description="Review one proposal or import a signature from an external EIP-191 wallet.")
    parser.add_argument("proposal_id")
    parser.add_argument("--retry-unknown", type=int, help="Reapprove only this exact unknown submission attempt")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--import-signature", action="store_true", help="Read one personal_sign signature from stdin")
    mode.add_argument("--revoke", action="store_true", help="Remove this local grant before signing")
    args = parser.parse_args()
    digest = args.proposal_id
    try:
        if args.revoke:
            records.approval_path(digest).unlink(missing_ok=True)
            return
        record = records.load("proposals", digest)
        if records.submitted(digest) is not None and args.retry_unknown is None:
            raise ValidationError("Already submitted. Check the transaction status.")
        text = message(digest, record, retry=args.retry_unknown)
        if not args.import_signature:
            sys.stdout.write(text)
            return
        signature = sys.stdin.readline(256).strip()
        _verify(text, signature)
        records.install_approval(digest, signature)
    except ValidationError as exc:
        raise SystemExit(exc.message) from exc


if __name__ == "__main__":
    main()

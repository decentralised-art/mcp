"""Isolated transport for the opt-in EVM contracts service."""
from __future__ import annotations

import os
import re

import requests

from .api_contracts import api_path, validate_query, validate_request, validate_response
from .config import DEFAULT_TIMEOUT
from .errors import AuthConfigurationError, DecentralisedArtMcpError, ValidationError


class ContractError(DecentralisedArtMcpError):
    code = "contract_error"


def configured() -> bool:
    return all(os.getenv(name, "").strip() for name in ("DCN_CONTRACTS_URL", "DCN_CONTRACTS_API_KEY"))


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
        self.session.headers.update({"Accept": "application/json", "X-DCN-Contracts-Key": key})

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def request(self, operation: str, payload: dict, *, address: str | None = None) -> dict:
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
            message = "Contracts request failed."
            if operation == "POST_contractCompile" and isinstance(error, dict):
                diagnostic = error.get("message")
                if isinstance(diagnostic, str):
                    details["compiler_diagnostic"] = diagnostic.replace(key, "[redacted]")[:1500]
            raise ContractError(message, details=details)
        try:
            data = response.json()
            validate_response(operation, data, status)
        except (ValidationError, ValueError) as exc:
            raise ContractError("Malformed contracts response.", details={"operation": operation}) from exc
        return data

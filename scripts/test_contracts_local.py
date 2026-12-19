#!/usr/bin/env python3
"""Exercise all EVM MCP tools against an isolated loopback DCN + Hardhat fixture.

Run with PYTHONPATH=src and explicit DCN_CONTRACTS_URL and DCN_CONTRACTS_API_KEY.
Never uses a configured wallet or sends to any non-loopback host.
"""
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import requests
from eth_account import Account
from eth_utils import keccak

from decentralised_art_mcp.context import clear_runtime_overrides, set_runtime_overrides
from decentralised_art_mcp.server import build_registries


RPC = "http://127.0.0.1:18545"
SERVICE = "http://127.0.0.1:18787/chain/contracts"
CHAIN = 31337
SOURCE = """// SPDX-License-Identifier: MIT
pragma solidity ^0.8.26;
contract Source {
    string public title;
    constructor(string memory title_) { title = title_; }
}
contract Reader {
    Source public source;
    event Changed(address indexed next);
    constructor(Source next) { select(next); }
    function select(Source next) public {
        source = next;
        emit Changed(address(next));
    }
    function read() external view returns (string memory) { return source.title(); }
}
"""


def main():
    if os.environ.get("DCN_CONTRACTS_URL") != SERVICE or not os.getenv("DCN_CONTRACTS_API_KEY"):
        raise SystemExit(f"Only {SERVICE} with an explicit test API key is allowed")
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    session = requests.Session()
    session.trust_env = False

    def rpc(method, *params):
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)}
        response = session.post(RPC, json=request, timeout=10, allow_redirects=False)
        response.raise_for_status()
        return response.json()["result"]

    assert int(rpc("eth_chainId"), 16) == CHAIN
    assert "hardhat" in rpc("web3_clientVersion").lower()
    owner = Account.create()
    rpc("hardhat_setBalance", owner.address, hex(10**19))
    session.close()
    with tempfile.TemporaryDirectory() as root:
        set_runtime_overrides(account_loader=lambda _: owner)
        try:
            with patch("decentralised_art_mcp.artifacts.DEFAULT_ARTIFACT_ROOT", root):
                exercise(owner)
        finally:
            clear_runtime_overrides()


def exercise(owner):
    registry, _ = build_registries()
    called = set()

    def invoke(tool, **params):
        name = f"core.evm_{tool}"
        response = registry.invoke(name, params)
        if not response["ok"]:
            raise RuntimeError(f"{name} failed: {response['error']}")
        called.add(name)
        return response["data"]

    assert invoke("health")["chain_id"] == CHAIN

    def compile_artifact(name):
        out = invoke("compile", sources={"Fixture.sol": SOURCE}, entry="Fixture.sol", contract=name)
        assert Path(out["artifact_path"]).is_file()
        return out["artifact_id"]

    def submit(**intent):
        p = invoke("prepare", chain_id=CHAIN, **{"from": owner.address}, **intent)
        submit_args = {"proposal_id": p["proposal_id"], "chain_id": CHAIN, "approve": True,
                       "max_fee_per_gas": "1000000000000", "max_total_cost": "1000000000000000000"}
        sent = invoke("send", **submit_args)
        duplicate = registry.invoke("core.evm_send", submit_args)
        assert not duplicate["ok"]
        for _ in range(20):
            result = invoke("confirm", proposal_id=p["proposal_id"])
            assert result["tx_hash"] == sent["tx_hash"]
            if result["status"] != "pending":
                assert result["status"] == "mined"
                return result
            time.sleep(0.25)
        raise TimeoutError("Local transaction remained pending")

    artifact = compile_artifact("Source")
    reader = compile_artifact("Reader")
    suffix = owner.address[2:10]
    b, c = [submit(kind="deploy", name=f"Mcp{label}{suffix}", artifact_id=artifact,
                   args=[label])["contract_address"] for label in ("B", "C")]
    relation = {"role": "source", "getter": "source()", "event": "Changed(address)", "field": "next"}
    name = f"McpA{suffix}"
    initial = submit(kind="deploy", name=name, artifact_id=reader, args=[b], dependencies=[relation])
    a = initial["contract_address"]
    deployed = invoke("deployment", chain_id=CHAIN, address=a, inline=True)
    assert deployed["name"] == name
    listing = invoke("deployments", chain_id=CHAIN, q=name)
    assert any(d["address"].lower() == a.lower() for d in listing["items"])

    def read():
        return invoke("call", chain_id=CHAIN, to=a, method="read()", block="latest")["result"]

    def edges(address, **kwargs):
        return invoke("dependencies", chain_id=CHAIN, address=address, **kwargs)["edges"]

    assert read() == ["B"]
    assert edges(a)[0]["to"].lower() == b.lower()
    assert edges(b, direction="in")[0]["from"].lower() == a.lower()
    submit(kind="write", to=a, method="select(address)", artifact_id=reader, args=[c])
    assert read() == ["C"]
    raw = invoke("call", chain_id=CHAIN, to=a, data="0x" + keccak(text="source()")[:4].hex(), block="latest")
    assert raw["return_data"].lower().endswith(c.lower()[2:])
    for _ in range(15):
        if edges(a)[0]["to"].lower() == c.lower():
            break
        time.sleep(0.25)
    assert edges(a)[0]["to"].lower() == c.lower()
    assert edges(a, at_block=initial["block_number"])[0]["to"].lower() == b.lower()
    assert len(edges(a, history=True)) >= 2
    assert not edges(b, direction="in")
    assert edges(c, direction="in")[0]["from"].lower() == a.lower()
    watch = invoke("watch", chain_id=CHAIN)
    assert watch["tracked"] >= 1
    follow = {"chain_id": CHAIN, "address": a, "from_block": initial["block_number"],
              "abi": deployed["abi"], "dependencies": [{"role": "second", "getter": "source()"}]}
    for _ in range(2):
        registered = invoke("follow", **follow)
        assert registered["address"].lower() == a.lower()
        assert registered["tracked"] == 2
    for _ in range(20):
        status = invoke("watch", chain_id=CHAIN, address=a)
        assert status["address"].lower() == a.lower()
        assert status["tracked"] == 2 and status["failed"] == 0
        roles = {role["role"]: role for role in status["roles"]}
        assert roles["second"]["from_block"] == initial["block_number"]
        if any(e["role"] == "second" and e["to"].lower() == c.lower() for e in edges(a)):
            break
        time.sleep(0.25)
    else:
        raise TimeoutError("Newly followed getter never caught up")
    assert len(called) == 11
    print(json.dumps({"ok": True, "chain": CHAIN, "calls": sorted(called),
                      "history": ["B", "C"], "deployments": 3, "writes": 1}))


if __name__ == "__main__":
    main()

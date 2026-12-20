"""Offline contracts integration with a fake HTTP transport and an ephemeral signer."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from eth_abi import encode
from eth_account import Account
from eth_utils import keccak

from decentralised_art_mcp.context import clear_runtime_overrides, set_runtime_overrides
from decentralised_art_mcp.contract_intent import intended_data
from decentralised_art_mcp.errors import ValidationError
from decentralised_art_mcp.server import build_registries


CHAIN = 31337
URL = "http://127.0.0.1:18787/chain/contracts"
KEY = "test-service-key"
ADDRESS = "0x" + "13" * 20
HASH = "0x" + "42" * 32
CODE = "0x60006000"
ABI = [{"type": "constructor", "inputs": [{"name": "title", "type": "string"}]}]


def response(data, status=200):
    return Mock(status_code=status, json=Mock(return_value=data))


class ContractsTests(unittest.TestCase):
    def setUp(self):
        def enable(patcher):
            value = patcher.start()
            self.addCleanup(patcher.stop)
            return value

        self.owner = Account.create()
        self.load_account = Mock(return_value=self.owner)
        set_runtime_overrides(account_loader=self.load_account)
        self.addCleanup(clear_runtime_overrides)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        enable(patch("decentralised_art_mcp.artifacts.DEFAULT_ARTIFACT_ROOT", directory.name))
        enable(patch.dict(os.environ, DCN_CONTRACTS_URL=URL, DCN_CONTRACTS_API_KEY=KEY))
        self.http = enable(patch("requests.Session.request", autospec=True))
        self.registry, _ = build_registries()
        self.intent = {"kind": "deploy", "chain_id": CHAIN, "from": self.owner.address,
                       "name": "Text", "bytecode": CODE, "abi": []}
        self.tx = {"type": 2, "chain_id": CHAIN, "from": self.owner.address, "to": None, "data": CODE,
                   "value": "0", "gas_limit": "100000", "nonce": 0, "max_fee_per_gas": "10",
                   "max_priority_fee_per_gas": "1"}
        self.prepared = {"id": HASH, "expires_at": int(time.time()) + 600, "max_cost": "1000000",
                         "transaction": self.tx}

    def invoke(self, tool, **params):
        answer = self.registry.invoke(f"core.evm_{tool}", params)
        self.assertTrue(answer["ok"], answer.get("error"))
        return answer["data"]

    def reject(self, tool, **params):
        answer = self.registry.invoke(f"core.evm_{tool}", params)
        self.assertFalse(answer["ok"])
        self.assertNotEqual(answer["error"]["code"], "internal_tool_error")
        return answer["error"]

    def proposal(self):
        self.http.return_value = response(self.prepared)
        return self.invoke("prepare", **self.intent)

    def approved(self, proposal):
        return {"proposal_id": proposal["proposal_id"], "chain_id": CHAIN, "approve": True,
                "max_fee_per_gas": "10", "max_total_cost": "1000000"}

    def test_opt_in_and_isolated_service_key(self):
        with patch.dict(os.environ, DCN_CONTRACTS_API_KEY=""):
            registry, _ = build_registries()
            self.assertEqual(registry.invoke("core.evm_health", {})["error"]["code"], "tool_not_found")
        for url in ("http://untrusted.invalid/contracts", "https://host.invalid/contracts",
                    "https://key@127.0.0.1/contracts", "https://localhost.invalid/contracts",
                    "http://localhost:65536/contracts", "https://127.0.0.1/other/contracts",
                    URL + "?query=x", URL + "/wrong"):
            with patch.dict(os.environ, DCN_CONTRACTS_URL=url):
                self.reject("health")
        for field in ("api_base", "private_key", "url", "rpc_url", "api_key"):
            self.reject("health", **{field: "unsupported"})
        self.http.assert_not_called()
        self.http.return_value = response({"chain_id": CHAIN, "status": "ok", "compilers": ["0.8.30"]})
        self.assertEqual(self.invoke("health")["chain_id"], CHAIN)
        (session, method, url), options = self.http.call_args
        self.assertEqual((method, url), ("GET", URL + "/health"))
        self.assertEqual(session.headers["X-DCN-Contracts-Key"], KEY)
        self.assertFalse(session.trust_env)
        self.assertFalse(options["allow_redirects"])
        self.http.return_value = response({"message": KEY}, status=302)
        self.assertNotIn(KEY, str(self.reject("health")))

    def test_compile_deploy_send_and_confirm(self):
        self.http.return_value = response({"abi": ABI, "bytecode": CODE, "runtime_template": CODE,
                                           "compiler": "0.8.30", "source_hashes": {"T.sol": HASH},
                                           "warnings": [], "artifact_hash": HASH})
        compiled = self.invoke("compile", sources={"T.sol": "contract Text {}"}, entry="T.sol", contract="Text")
        self.assertNotIn("bytecode", compiled)
        self.assertEqual(json.loads(Path(compiled["artifact_path"]).read_text())["abi"], ABI)
        self.tx["data"] = CODE + encode(["string"], ["Świat"]).hex()
        del self.intent["abi"], self.intent["bytecode"]
        self.intent.update(artifact_id=compiled["artifact_id"], args=["Świat"])
        proposal = self.proposal()
        self.assertNotIn("data", proposal["transaction"])
        self.assertEqual(self.http.call_args.kwargs["json"]["abi"], ABI)
        self.load_account.assert_not_called()

        def relay(session, method, url, *, json, **_):
            self.assertEqual((method, url), ("POST", URL + "/send"))
            self.assertEqual(set(json), {"id", "raw_tx"})
            self.assertEqual(Account.recover_transaction(json["raw_tx"]), self.owner.address)
            self.assertTrue(json["raw_tx"].startswith("0x02"))
            return response({"id": HASH, "tx_hash": "0x" + keccak(hexstr=json["raw_tx"]).hex(),
                             "status": "pending"})

        self.http.side_effect = relay
        sent = self.invoke("send", **self.approved(proposal))
        self.assertNotIn("raw_tx", sent)
        self.reject("send", **self.approved(proposal))
        self.assertEqual(self.http.call_count, 3)
        self.http.side_effect = None
        self.http.return_value = response({"id": HASH, "tx_hash": sent["tx_hash"], "status": "mined",
                                           "contract_address": ADDRESS})
        receipt = self.invoke("confirm", proposal_id=proposal["proposal_id"])
        self.assertEqual(receipt["contract_address"], ADDRESS)
        self.assertEqual(self.http.call_args.kwargs["json"], {"tx_hash": sent["tx_hash"], "id": HASH})
        self.assertEqual(self.load_account.call_count, 1)

    def test_inconsistent_preparations_never_reach_local_signer(self):
        changes = {"from": ADDRESS, "to": ADDRESS, "chain_id": 1, "type": 1, "value": "1", "data": "0xdead",
                   "gas_limit": "99000", "max_priority_fee_per_gas": "11", "nonce": -1}
        for field, value in changes.items():
            with self.subTest(field=field):
                self.http.return_value = response({**self.prepared, "transaction": {**self.tx, field: value}})
                self.reject("prepare", **self.intent)
        self.http.return_value = response({**self.prepared, "expires_at": 1})
        self.reject("prepare", **self.intent)
        self.load_account.assert_not_called()

    def test_send_requires_valid_origin_approval_account_limits_and_intact_proposal(self):
        proposal = self.proposal()
        approved = self.approved(proposal)
        for modify in ({"approve": False}, {"max_fee_per_gas": "9"}, {"max_total_cost": "999999"},
                       {"chain_id": 1}, {"max_total_cost": "1e25"}, {"proposal_id": "../x"}):
            self.reject("send", **{**approved, **modify})
        with patch.dict(os.environ, DCN_CONTRACTS_URL="http://localhost:18787/contracts"):
            self.reject("send", **approved)
        self.load_account.assert_not_called()
        self.load_account.return_value = Account.create()
        self.reject("send", **approved)
        self.load_account.return_value = self.owner
        Path(proposal["proposal_path"]).write_text("{}")
        self.reject("send", **approved)
        self.assertEqual(self.http.call_count, 1)

    def test_uncertain_receipt_is_recoverable_without_rebroadcast(self):
        self.intent = {"kind": "write", "chain_id": CHAIN, "from": self.owner.address, "to": ADDRESS,
                       "data": "0x"}
        self.tx.update(to=ADDRESS, data="0x")
        proposal = self.proposal()
        self.http.side_effect = requests.Timeout("lost response")
        error = self.reject("send", **self.approved(proposal))
        tx_hash = error["details"]["tx_hash"]
        self.assertEqual(tx_hash, "0x" + keccak(hexstr=self.http.call_args.kwargs["json"]["raw_tx"]).hex())
        self.reject("send", **self.approved(proposal))
        self.assertEqual(self.http.call_count, 2)
        self.http.side_effect = None
        self.http.return_value = response({"status": "mined", "tx_hash": HASH, "id": HASH})
        self.reject("confirm", proposal_id=proposal["proposal_id"])
        self.http.return_value = response({"status": "pending", "tx_hash": tx_hash, "id": HASH})
        self.assertEqual(self.invoke("confirm", proposal_id=proposal["proposal_id"])["status"], "pending")
        self.assertEqual(self.invoke("confirm", id=HASH, tx_hash=tx_hash)["status"], "pending")

    def test_raw_and_typed_call_modes_are_exclusive_and_large_results_saved(self):
        common = {"chain_id": CHAIN, "to": ADDRESS}
        self.reject("call", **common, method="read()", data="0x")
        self.reject("prepare", **common, kind="write", method="run", data="0x", **{"from": ADDRESS})
        self.http.assert_not_called()
        result = {**common, "block_number": 5, "block_hash": HASH, "data": "0x",
                  "return_data": "0x" + "ab" * 9000, "result": []}
        self.http.return_value = response(result)
        saved = self.invoke("call", **common, data="0x")
        self.assertTrue(saved["saved"])
        self.assertEqual(json.loads(Path(saved["result_path"]).read_text()), result)
        self.assertEqual(self.invoke("call", **common, method="read()", inline=True), result)
        self.http.return_value = response({**result, "chain_id": 1})
        self.reject("call", **common, data="0x")
        self.load_account.assert_not_called()

    def test_dependency_history_and_nullable_results(self):
        common = {"chain_id": CHAIN, "address": ADDRESS}
        edge = {"from": ADDRESS, "to": None, "role": "source", "block_number": 9,
                "block_hash": HASH, "source": "getter", "tx_hash": None}
        self.http.return_value = response({**common, "direction": "out", "edges": [edge], "truncated": False})
        graph = self.invoke("dependencies", **common, at_block=10, direction="out", history=True)
        self.assertEqual(graph["edges"], [edge])
        self.assertEqual(self.http.call_args.args[2], URL + "/dependencies/" + ADDRESS)
        self.assertEqual(self.http.call_args.kwargs["params"],
                         {"chain_id": CHAIN, "at_block": 10, "direction": "out", "history": "true"})
        self.reject("dependencies", **common, direction="in")
        self.http.return_value = response({"chain_id": CHAIN, "tip": None, "tracked": 2, "failed": 0})
        self.assertIsNone(self.invoke("watch", chain_id=CHAIN)["tip"])

    def test_follow_persists_rules_without_signing_and_filtered_watch_uses_query(self):
        target = {"chain_id": CHAIN, "address": ADDRESS}
        abi = [{"type": "function", "name": "source", "stateMutability": "view",
                "inputs": [], "outputs": [{"type": "address", "name": ""}]}]
        rule = {"role": "s", "getter": "source()"}
        request = {**target, "abi": abi, "from_block": 8, "dependencies": [rule]}
        role = {"role": "s", "from_block": 8, "indexed_through": None, "failed": False}
        state = {**target, "tip": 10, "tracked": 1, "failed": 0, "roles": [role]}
        self.http.return_value = response(state)
        for _ in range(2):
            self.assertEqual(self.invoke("follow", **request), state)
            self.assertEqual(self.http.call_args.args[1:], ("POST", URL + "/follow"))
            self.assertEqual(self.http.call_args.kwargs["json"], request)
        self.assertEqual(self.invoke("watch", **target), state)
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/watch"))
        self.assertEqual(self.http.call_args.kwargs["params"], target)
        self.http.return_value = response({**state, "address": self.owner.address})
        self.reject("watch", **target)
        self.reject("follow", **request)
        for status in (404, 409):
            self.http.return_value = response({"code": "invalid_target"}, status=status)
            self.assertEqual(self.reject("follow", **request)["details"]["status_code"], status)
        self.http.reset_mock()
        for bad in ([], [rule, rule], [rule] * 33, [{**rule, "address": ADDRESS}],
                    [{"role": "s", "address": ADDRESS}], [{"role": "s", "event": "Changed(address)"}]):
            self.reject("follow", **{**request, "dependencies": bad})
        self.reject("follow", **{**request, "from_block": -1})
        self.http.assert_not_called()
        self.load_account.assert_not_called()

    def test_only_explicit_nonce_gap_allows_manual_retry_before_expiry(self):
        params = self.approved(self.proposal())
        self.http.return_value = response({"code": "nonce_gap"}, 409)
        error = self.reject("send", **params)
        self.assertIn("before relay", error["message"])
        self.assertEqual(self.http.call_count, 2)
        raw = self.http.call_args.kwargs["json"]["raw_tx"]
        tx_hash = "0x" + keccak(hexstr=raw).hex()
        self.reject("send", **{**params, "approve": False})
        self.assertEqual(self.http.call_count, 2)
        self.http.return_value = response({"status": "pending", "id": HASH, "tx_hash": tx_hash})
        self.assertEqual(self.invoke("send", **params)["tx_hash"], tx_hash)
        self.assertEqual(self.http.call_args.kwargs["json"]["raw_tx"], raw)
        self.reject("send", **params)
        self.assertEqual(self.http.call_count, 3)

    def test_other_rejections_keep_the_one_shot_claim(self):
        for i, (status, reason) in enumerate([(409, "nonce_used"), (422, "nonce_gap"), (503, "failed")]):
            self.prepared["id"] = "0x" + str(i) * 64
            params = self.approved(self.proposal())
            self.http.return_value = response({"code": reason}, status)
            self.reject("send", **params)
            before = self.http.call_count
            self.reject("send", **params)
            self.assertEqual(self.http.call_count, before)

    def test_discovery_uses_artifact_without_creation_bytes_and_binds_address_block(self):
        self.http.return_value = response({"abi": ABI, "bytecode": CODE, "runtime_template": CODE,
                                           "compiler": "0.8.30", "source_hashes": {"T.sol": HASH},
                                           "warnings": [], "artifact_hash": HASH})
        artifact = self.invoke("compile", sources={"T.sol": "contract Text {}"}, entry="T.sol", contract="Text")
        args = {"chain_id": CHAIN, "address": ADDRESS, "block": 7, "artifact_id": artifact["artifact_id"]}
        found = {"chain_id": CHAIN, "address": ADDRESS, "block_number": 7, "block_hash": HASH,
                 "code_hash": HASH, "findings": [{"address": ADDRESS, "source": "literal", "evidence": "code"}],
                 "dynamic_sites": [{"pc": 5, "op": "STATICCALL"}], "unresolved": [], "truncated": False}
        self.http.return_value = response(found)
        self.assertEqual(self.invoke("discover", **args), found)
        self.assertEqual(self.http.call_args.args[1:], ("POST", URL + "/discover"))
        self.assertEqual(self.http.call_args.kwargs["json"],
                         {"chain_id": CHAIN, "address": ADDRESS, "block": 7, "abi": ABI})
        for mismatch in ({"address": self.owner.address}, {"block_number": 9}, {"chain_id": 1}):
            self.http.return_value = response({**found, **mismatch})
            self.reject("discover", **args)
        self.http.reset_mock()
        self.reject("discover", **args, abi=ABI)
        self.reject("discover", **args, rpc_url="invalid")
        self.http.assert_not_called()
        self.load_account.assert_not_called()

    def test_execution_index_progress_and_gap(self):
        args = {"chain_id": CHAIN}
        pending = {**args, "from_block": 0, "tip": 10, "indexed_through": None, "block_hash": None,
                   "complete": False, "transactions": 0, "failed_block": 0, "error": "trace_unavailable"}
        self.http.return_value = response(pending)
        self.assertEqual(self.invoke("index", **args, max_blocks=8), pending)
        self.assertEqual(self.http.call_args.args[1:], ("POST", URL + "/index"))
        self.assertEqual(self.http.call_args.kwargs["json"], {**args, "max_blocks": 8})
        self.assertEqual(self.invoke("index_status", **args), pending)
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/index"))
        self.assertEqual(self.http.call_args.kwargs["params"], args)
        self.http.return_value = response({**pending, "chain_id": 1})
        self.reject("index", **args)
        self.reject("index_status", **args)
        self.http.reset_mock()
        for limit in (0, 129, True):
            self.reject("index", **args, max_blocks=limit)
        self.reject("index_status", **args, max_blocks=1)
        self.http.assert_not_called()
        self.load_account.assert_not_called()

    def test_historical_execution_binds_hash_and_validates_frames(self):
        query = {"chain_id": CHAIN, "tx_hash": HASH}
        frame = {"path": [], "op": "TX", "from": self.owner.address, "to": ADDRESS, "context": ADDRESS,
                 "entered": True, "success": True, "reverted": False, "step": 0}
        access = {"path": [], "op": "SLOAD", "from": ADDRESS, "to": ADDRESS, "slot": HASH,
                  "step": 1, "reverted": False}
        trace = {**query, "block_number": 7, "block_hash": HASH, "tx_index": 0, "success": True,
                 "frames": [frame], "accesses": [access]}
        self.http.return_value = response(trace)
        self.assertEqual(self.invoke("execution", **query), trace)
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/execution"))
        self.assertEqual(self.http.call_args.kwargs["params"], query)
        trace.update(data=CODE, return_data="0x", value="0", gas_used="21000", block_timestamp=100)
        self.http.return_value = response(trace)
        self.assertEqual(self.invoke("execution", **query), trace)
        for mismatch in ({"tx_hash": "0x" + "ac" * 32}, {"chain_id": 1}, {"frames": []},
                         {"block_timestamp": -1}, {"value": "-1"}, {"gas_used": 20},
                         {"data": "0x1"}, {"return_data": "abc"},
                         {"frames": [{**frame, "path": [-1]}]}, {"accesses": [{**access, "slot": CODE}]}):
            self.http.return_value = response({**trace, **mismatch})
            self.reject("execution", **query)
        self.http.reset_mock()
        self.reject("execution", chain_id=CHAIN, tx_hash=CODE)
        self.http.assert_not_called()
        self.load_account.assert_not_called()

    def test_observation_response_binds_range_direction_kind_and_coverage(self):
        query = {"chain_id": CHAIN, "address": ADDRESS, "direction": "in", "kind": "all",
                 "from_block": 6, "to_block": 7}
        scope = {"chain_id": CHAIN, "from_block": 0, "tip": 12, "indexed_through": 7, "block_hash": HASH,
                 "complete": False, "transactions": 2, "failed_block": None, "error": None}
        frame = {"path": [0], "op": "STATICCALL", "from": self.owner.address, "to": ADDRESS,
                 "context": ADDRESS, "entered": True, "success": True, "reverted": True, "step": 2}
        access = {"path": [0], "op": "BALANCE", "from": self.owner.address, "to": ADDRESS,
                  "slot": None, "step": 3, "reverted": True}
        row = {"block_hash": HASH, "tx_hash": HASH, "block_number": 7, "tx_index": 0}
        call = {**row, "kind": "call", "frame": frame}
        state = {**row, "kind": "access", "access": access}
        result = {**query, "complete": True, "coverage": scope, "total": 2, "truncated": False,
                  "items": [call, state]}
        self.http.return_value = response(result)
        self.assertEqual(self.invoke("observations", **query, strict=True), result)
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/observations/" + ADDRESS))
        self.assertEqual(self.http.call_args.kwargs["params"],
                         {**{k: v for k, v in query.items() if k != "address"}, "strict": "true"})
        for mismatch in ({"complete": False}, {"kind": "call"}, {"direction": "out"}, {"to_block": 9},
                         {"coverage": {**scope, "chain_id": 1}}, {"items": [{**call, "access": access}]},
                         {"items": [{**call, "frame": {**frame, "to": self.owner.address}}]},
                         {"items": [{**call, "block_number": 8}]}, {"items": [{**state, "kind": "call"}]}):
            self.http.return_value = response({**result, **mismatch})
            self.reject("observations", **query, strict=True)
        self.http.return_value = response({**result, "items": [call] * 100, "total": 200, "truncated": True})
        summary = self.invoke("observations", **query)
        self.assertTrue(summary["saved"] and summary["complete"] and summary["truncated"])
        self.assertEqual(summary["coverage"], scope)
        self.http.reset_mock()
        self.reject("observations", **query, limit=201)
        self.reject("observations", **{**query, "kind": "garbage"})
        self.reject("observations", **{**query, "address": "../fake"})
        self.http.assert_not_called()
        self.load_account.assert_not_called()

    def test_simulation_never_signs_and_preserves_a_revert(self):
        inputs = {"chain_id": CHAIN, "to": ADDRESS, "data": CODE, "from": self.owner.address}
        frame = {"path": [], "op": "TX", "from": self.owner.address, "to": ADDRESS, "context": ADDRESS,
                 "entered": True, "success": False, "reverted": True, "step": 0}
        simulated = {"chain_id": CHAIN, "to": ADDRESS, "data": CODE, "block_number": 5,
                     "block_hash": HASH, "return_data": "0xdead", "result": [], "simulated": True,
                     "success": False, "gas_used": "123", "frames": [frame], "accesses": []}
        self.http.return_value = response(simulated)
        self.assertEqual(self.invoke("simulate", **inputs), simulated)
        self.assertEqual(self.http.call_args.args[1:], ("POST", URL + "/simulate"))
        self.assertEqual(self.http.call_args.kwargs["json"], inputs)
        for mismatch in ({"to": self.owner.address}, {"chain_id": 1}, {"success": True}, {"data": "0x"},
                         {"simulated": False}, {"frames": [{**frame, "from": ADDRESS}]}):
            self.http.return_value = response({**simulated, **mismatch})
            self.reject("simulate", **inputs)
        self.http.reset_mock()
        self.reject("simulate", **inputs, method="read()")
        self.reject("simulate", **inputs, approve=True)
        self.http.assert_not_called()
        self.load_account.assert_not_called()

    def test_overloaded_methods_tuples_bytes_and_large_integers(self):
        abi = [{"type": "function", "name": "run", "inputs": [{"type": "tuple[]", "components": [
            {"name": "x", "type": "uint256"}, {"name": "y", "type": "bytes"}]}]},
            {"type": "function", "name": "run", "inputs": []}]
        method = "run((uint256,bytes)[])"
        intent = {"kind": "write", "abi": abi, "method": method, "args": [[{"x": str(2**200), "y": "0xed"}]]}
        expected = keccak(text=method)[:4] + encode(["(uint256,bytes)[]"], [[(2**200, b"\xed")]])
        self.assertEqual(intended_data(intent), "0x" + expected.hex())
        with self.assertRaises(ValidationError):
            intended_data({**intent, "method": "run"})
        with self.assertRaises(ValidationError):
            intended_data({**intent, "args": [[{"x": "1"}]]})


if __name__ == "__main__":
    unittest.main()

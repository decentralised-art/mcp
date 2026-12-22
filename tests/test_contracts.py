"""Offline contracts integration with a fake HTTP transport and an ephemeral signer."""
import io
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
from eth_account.messages import encode_defunct
from jsonschema import Draft202012Validator
from eth_utils import keccak

from decentralised_art_mcp import contract_approval, contract_records
from decentralised_art_mcp.context import clear_runtime_overrides, context_from_params, set_runtime_overrides
from decentralised_art_mcp.contract_intent import intended_data
from decentralised_art_mcp.contracts import ContractsClient
from decentralised_art_mcp.errors import AuthConfigurationError, ValidationError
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
        enable(patch.dict(os.environ, DCN_CONTRACTS_URL=URL, DCN_CONTRACTS_API_KEY=KEY,
                          API_BASE="http://127.0.0.1:18787/chain", PRIVATE_KEY="", DCN_EVM_SENDER="",
                          DCN_EVM_APPROVER="", DCN_EVM_TEST_ONLY="hardhat-31337", DCN_EVM_PROJECT="local",
                          DCN_EVM_CHAIN_ID="31337", DCN_PT_CHAIN_ID="31337"))
        self.http = enable(patch("requests.Session.request", autospec=True))
        # Isolate tests for the send transport. Other cases exercise the live
        # preflight contract here and the complete signer in the stdio suite.
        self.preflight = ContractsClient.preflight
        def preflight(client, prepared, retry):
            if retry is not None:
                return self.preflight(client, prepared, retry)
            return {"status": "prepared", "preflight": True}
        enable(patch.object(ContractsClient, "preflight", preflight))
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

    def test_missing_local_proposal_recovers_same_key(self):
        save = contract_records.save

        def no_space(kind, value):
            if kind == "proposals":
                raise OSError("no space")
            return save(kind, value)

        self.http.return_value = response(self.prepared)
        with patch.object(contract_records, "save", no_space):
            details = self.reject("prepare", **self.intent)["details"]
        self.assertEqual(len(details["request_id"]), 64)
        recovered = self.proposal()
        self.assertEqual(recovered["idempotency_key"], details["idempotency_key"])
        self.assertEqual(recovered["request_id"], details["request_id"])
        self.assertNotEqual(self.proposal()["idempotency_key"], details["idempotency_key"])

    def test_claim_survives_failure_before_service_receives_request(self):
        proposal = self.proposal()
        options = self.approved(proposal)
        self.http.side_effect = requests.Timeout()
        failed = self.reject("send", **options)["details"]
        self.http.side_effect = [
            response({"id": HASH, "chain_id": CHAIN, "preflight": True, "attempts": 0, "status": "prepared",
                      "proposal": self.prepared}),
            response({"id": HASH, "tx_hash": failed["tx_hash"], "status": "pending"})]
        sent = self.invoke("send", **options, retry_unknown=0)
        self.assertNotIn("retry_unknown", self.http.call_args.kwargs["json"])
        self.assertEqual(sent["tx_hash"], failed["tx_hash"])
        self.reject("send", **options)

    def test_recovery_requires_new_approval_bound_to_attempt(self):
        proposal = self.proposal()
        digest = proposal["proposal_id"]
        record = contract_records.load("proposals", digest)
        signer = Account.create()
        with patch.dict(os.environ, DCN_EVM_TEST_ONLY="", DCN_EVM_SENDER=self.owner.address,
                        DCN_EVM_APPROVER=signer.address):
            def install(retry):
                msg = contract_approval.message(digest, record, retry=retry)
                sig = "0x" + bytes(signer.sign_message(encode_defunct(text=msg)).signature).hex()
                contract_records.install_approval(digest, sig)
            install(None)
            contract_records.claim(digest, {"id": HASH, "tx_hash": HASH})
            with self.assertRaises(ValidationError):
                contract_approval.authorize(digest, record, retry=1)
            contract_records.approval_path(digest).unlink()
            install(1)
            contract_approval.authorize(digest, record, retry=1)
            with self.assertRaises(ValidationError):
                contract_approval.authorize(digest, record, retry=2)

    def test_explicit_unknown_retry_checks_original_before_relay(self):
        proposal = self.proposal()
        options = self.approved(proposal)
        self.http.side_effect = requests.Timeout()
        info = self.reject("send", **options)["details"]
        base = {"id": HASH, "tx_hash": info["tx_hash"]}
        status = {**base, "chain_id": CHAIN, "preflight": True, "status": "unknown", "attempts": 1, "proposal": self.prepared}
        self.http.side_effect = [response(status), response(status), response({**base, "status": "pending"})]
        self.reject("send", **options, retry_unknown=2)
        self.assertEqual(self.invoke("send", **options, retry_unknown=1)["tx_hash"], base["tx_hash"])
        body = self.http.call_args.kwargs["json"]
        self.assertEqual(body["retry_unknown"], 1)
        self.assertEqual("0x" + keccak(hexstr=body["raw_tx"]).hex(), base["tx_hash"])

    def test_preflight_happens_before_accessing_a_signer(self):
        proposal = self.proposal()
        options = self.approved(proposal)
        with patch.object(ContractsClient, "preflight", self.preflight):
            for reason in ("insufficient_funds", "nonce_used", "proposal_changed"):
                self.http.return_value = response({"code": reason}, 409)
                err = self.reject("send", **options)
                self.assertEqual(err["details"]["reason"], reason)
                self.assertEqual(self.http.call_args.kwargs["json"],
                                 {"chain_id": CHAIN, "preflight": True, "id": HASH})
        self.load_account.assert_not_called()
        self.assertIsNone(contract_records.submitted(proposal["proposal_id"]))

    def test_incomplete_fixture_cannot_start(self):
        for name in ("DCN_EVM_CHAIN_ID", "DCN_PT_CHAIN_ID", "API_BASE", "DCN_CONTRACTS_URL"):
            with patch.dict(os.environ, {name: ""}), self.assertRaises(AuthConfigurationError):
                build_registries()
        self.http.assert_not_called()

    def test_dual_mode_requires_pt_chain_and_local_origin(self):
        with patch.dict(os.environ, API_BASE="https://invalid.invalid/chain"):
            with self.assertRaises(AuthConfigurationError):
                build_registries()
        result = self.registry.invoke("core.publish_entity", {
            "kind": "connector", "name": "local", "record_path": "pt/example.json",
            "max_fee_per_gas": 10, "max_total_fee": 1000})
        self.assertIn("chain_id", result["error"]["message"])
        self.http.assert_not_called()

    def test_opt_in_and_isolated_service_key(self):
        with patch.dict(os.environ, DCN_CONTRACTS_API_KEY=""):
            with self.assertRaises(AuthConfigurationError):
                build_registries()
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
                                           "source_licenses": {"T.sol": "MIT"},
                                           "warnings": [], "artifact_hash": HASH})
        compiled = self.invoke("compile", sources={"T.sol": "contract Text {}"}, entry="T.sol", contract="Text")
        self.assertNotIn("bytecode", compiled)
        self.assertEqual(compiled["source_licenses"], {"T.sol": "MIT"})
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
        edge = {"version": 1, "from": ADDRESS, "to": None, "role": "source", "block_number": 9,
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
        role = {"version": 1, "start_hash": HASH, "role": "s", "from_block": 8, "indexed_through": None, "failed": False}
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

    def test_external_approval_cli_verifies_exact_proposal_and_revocation_before_key_access(self):
        approver = Account.create()
        with patch.dict(os.environ, DCN_EVM_TEST_ONLY="", DCN_EVM_SENDER=self.owner.address,
                        DCN_EVM_APPROVER=approver.address):
            proposal = self.proposal()
            digest = proposal["proposal_id"]
            send = self.approved(proposal)
            self.reject("send", **send)
            argv = ["dcn-evm-approval", digest]
            with patch("sys.argv", argv), patch("sys.stdout", new_callable=io.StringIO) as display:
                contract_approval.main()
                message = display.getvalue()
            details = json.loads(message.split("\n", 1)[1])
            self.assertEqual(details["from"], self.owner.address.lower())
            self.assertEqual(details["max_total_wei"], "1000000")
            self.assertEqual(details["proposal_id"], digest)

            def approve(text):
                signature = "0x" + approver.sign_message(encode_defunct(text=text)).signature.hex()
                with patch("sys.argv", argv + ["--import-signature"]), patch("sys.stdin", io.StringIO(signature)):
                    contract_approval.main()

            with self.assertRaises(SystemExit):
                approve(message + "changed")
            approve(message)
            with patch.dict(os.environ, DCN_EVM_APPROVER=Account.create().address):
                self.reject("send", **send)
            with patch("sys.argv", argv + ["--revoke"]):
                contract_approval.main()
            self.reject("send", **send)
            self.load_account.assert_not_called()
            self.assertEqual(self.http.call_count, 1)
            approve(message)

            def relay(session, method, url, *, json, **_):
                return response({"id": HASH, "tx_hash": "0x" + keccak(hexstr=json["raw_tx"]).hex(),
                                 "status": "pending"})

            self.http.side_effect = relay
            self.assertEqual(self.invoke("send", **send)["status"], "pending")
            self.reject("send", **send)
            self.load_account.assert_called_once()

    def test_default_deny_missing_grant_and_ephemeral_profile_requires_exact_fixture(self):
        proposal = self.proposal()
        for change in ({"DCN_EVM_TEST_ONLY": ""}, {"PRIVATE_KEY": "unused"},
                       {"API_BASE": "http://127.0.0.1:19000/chain"},
                       {"DCN_EVM_SENDER": self.owner.address, "DCN_EVM_APPROVER": self.owner.address}):
            with patch.dict(os.environ, change):
                self.reject("send", **self.approved(proposal))
        self.load_account.assert_not_called()

    def test_dedicated_sender_and_pinned_pt_origin_for_dual_mode(self):
        with patch.dict(os.environ, DCN_EVM_SENDER=self.owner.address, API_BASE="", DCN_EVM_TEST_ONLY=""):
            self.assertEqual(context_from_params({}).api_base, "http://127.0.0.1:18787/chain")
            with self.assertRaises(ValidationError):
                context_from_params({"api_base": "http://elsewhere.invalid"})
            self.reject("prepare", **{**self.intent, "from": ADDRESS})
            result = self.registry.invoke("core.prepare_publication", {"kind": "connector", "name": "local"})
            self.assertFalse(result["ok"])
            self.assertIn("separate PT account", result["error"]["message"])
            self.assertEqual(contract_approval.pt_signer(Account.create()).address[:2], "0x")
            with patch.dict(os.environ, DCN_EVM_APPROVER=self.owner.address, DCN_EVM_SENDER=ADDRESS):
                with self.assertRaises(ValidationError):
                    contract_approval.pt_signer(self.owner)
            result = self.registry.invoke("core.publish_entity", {
                "kind": "connector", "name": "local", "chain_id": CHAIN, "record_path": "contracts/submitted/test.json",
                "max_fee_per_gas": 10, "max_total_fee": 1000})
            self.assertFalse(result["ok"])
            self.assertIn("PT record path", result["error"]["message"])
            self.http.assert_not_called()
        with patch.dict(os.environ, DCN_CONTRACTS_API_KEY=""):
            with self.assertRaises(AuthConfigurationError):
                context_from_params({"api_base": "http://127.0.0.1:8888"})

    def test_preflight_canonical_signature_and_recovery_key_before_network(self):
        abi = [{"type": "function", "name": "set", "inputs": [{"type": "uint256"}], "outputs": []}]
        intent = {"kind": "write", "chain_id": CHAIN, "from": self.owner.address, "to": ADDRESS,
                  "abi": abi, "method": "set(uint)", "args": [2]}
        self.reject("prepare", **intent)
        self.reject("prepare", **{**intent, "abi": [{**abi[0], "inputs": [{"type": "uint"}]}]})
        self.http.assert_not_called()
        intent.update(method="set(uint256)", idempotency_key="retry-key-5")
        self.http.side_effect = requests.Timeout("lost response")
        error = self.reject("prepare", **intent)
        self.assertEqual(error["details"]["idempotency_key"], intent["idempotency_key"])
        self.assertEqual(contract_records.load("requests", error["details"]["request_id"])["intent"], intent)
        self.http.side_effect = None
        self.tx.update(to=ADDRESS, data=intended_data(intent))
        self.http.return_value = response(self.prepared)
        first = self.invoke("prepare", **intent)
        self.assertEqual(first["proposal_id"], self.invoke("prepare", **intent)["proposal_id"])
        self.assertEqual(first["transaction"]["nonce"], 0)
        self.http.return_value = response({"chain_id": CHAIN, "id": HASH, "status": "prepared",
                                           "proposal": self.prepared, "attempts": 0})
        self.assertEqual(self.invoke("status", chain_id=CHAIN, idempotency_key="retry-key-5")["id"], HASH)
        self.reject("status", chain_id=CHAIN, id=HASH, idempotency_key="retry-key-5")

    def test_paged_result_roundtrip_with_unicode_and_project_scope(self):
        original = {"text": "ś🕊" * 4600, "chain_id": CHAIN}
        digest, result_path = contract_records.save("results", original)
        parts = []
        offset = 0
        while offset is not None:
            out = self.invoke("result", result_id=digest, offset=offset, limit=999)
            self.assertLessEqual(len(out["text"]), 999)
            parts.append(out["text"])
            offset = out["next_offset"]
        self.assertEqual(json.loads("".join(parts)), original)
        with patch.dict(os.environ, DCN_EVM_PROJECT="unrelated"):
            self.reject("result", result_id=digest)
        self.reject("result", result_id=digest, offset=1000000)
        self.reject("result", result_id=digest, limit=0)
        Path(result_path).write_text("{}")
        self.reject("result", result_id=digest)
        self.http.assert_not_called()

    def test_optional_compile_input_retention(self):
        request = {"sources": {"T.sol": "contract Text {}"}, "entry": "T.sol", "contract": "Text"}
        self.http.return_value = response({"abi": ABI, "bytecode": CODE, "runtime_template": CODE,
                                           "compiler": "0.8.30", "source_hashes": {"T.sol": HASH},
                                           "warnings": [], "artifact_hash": HASH})
        self.assertNotIn("inputs_id", self.invoke("compile", **request))
        saved = self.invoke("compile", **request, retain_inputs=True)
        self.assertEqual(self.http.call_args.kwargs["json"], request)
        record = contract_records.load("compiler-inputs", saved["inputs_id"])
        self.assertEqual(record["artifact_id"], saved["artifact_id"])
        self.assertEqual(record["request"], request)

    def test_schema_variants_advertise_only_supported_combinations(self):
        specs = {t["full_name"]: t["input_schema"] for t in self.registry.describe_tools()}
        checks = {"prepare": {"kind": "deploy", "chain_id": CHAIN, "from": ADDRESS},
                  "confirm": {}, "call": {"chain_id": CHAIN, "to": ADDRESS},
                  "simulate": {"chain_id": CHAIN, "to": ADDRESS},
                  "status": {"chain_id": CHAIN}, "update_watch": {"chain_id": CHAIN, "address": ADDRESS,
                     "action": "reanchor", "role": "foo", "expected_hash": HASH}}
        for name, payload in checks.items():
            schema = specs["core.evm_" + name]
            Draft202012Validator.check_schema(schema)
            self.assertFalse(Draft202012Validator(schema).is_valid(payload), name)
            self.reject(name, **payload)
        self.http.assert_not_called()

    def test_strict_graph_and_prepared_deployment_simulation(self):
        graph = {"chain_id": CHAIN, "address": ADDRESS, "direction": "out", "truncated": False, "edges": []}
        self.http.return_value = response({**graph, "complete": False})
        self.reject("dependencies", chain_id=CHAIN, address=ADDRESS, strict=True)
        self.http.return_value = response({**graph, "complete": True, "next_cursor": "v1"})
        self.assertEqual(self.invoke("dependencies", chain_id=CHAIN, address=ADDRESS, strict=True)["next_cursor"], "v1")
        frame = {"path": [], "op": "CREATE", "from": self.owner.address, "to": ADDRESS, "context": ADDRESS,
                 "entered": True, "success": True, "reverted": False, "step": 0}
        result = {"chain_id": CHAIN, "to": None, "data": CODE, "block_number": 5, "block_hash": HASH,
                  "return_data": "0x", "result": [], "simulated": True, "success": True, "gas_used": "123",
                  "frames": [frame], "accesses": [], "mode": "prepared", "intent_id": HASH}
        self.http.return_value = response(result)
        self.assertEqual(self.invoke("simulate", chain_id=CHAIN, intent_id=HASH), result)
        self.reject("simulate", chain_id=CHAIN, intent_id="0x" + "ac" * 32)

    def test_deployments_method_filter_and_indexed_usage(self):
        self.http.return_value = response({"items": [], "total": 0})
        filters = {"q_method": "set(uint256)", "q_abi": "uint256", "q_status": "compiled"}
        result = self.invoke("deployments", chain_id=CHAIN, q_used=False, **filters)
        self.assertEqual(result["total"], 0)
        self.assertEqual(self.http.call_args.kwargs["params"], dict(filters, chain_id=CHAIN, q_used="false"))
        self.reject("deployments", chain_id=CHAIN, q_status="invalid")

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

"""Contract cache, scoped graph and metered job tests with no external transport."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

from decentralised_art_mcp.server import build_registries


URL = "http://127.0.0.1:18787/chain/contracts"
KEY = "test-service-key"
A, B = ("0x" + char * 40 for char in "ab")
BLOCK, TX, ID = ("0x" + char * 64 for char in "cde")
SCOPE = dict(chain_id=1, address=A, direction="in", from_block=40, to_block=41)
FRAME = {"from": B, "to": A, "op": "CALL", "trace_address": [0], "tx_hash": TX, "tx_index": 1,
         "depth": 1, "height": 41, "hash": BLOCK, "selector": None, "success": True,
         "reverted": None, "evidence_id": ID}
PAGE = dict(chain_id=1, from_block=40, to_block=41, source="trace_filter", anchor_hash=BLOCK,
            cache_hit=True, checked=False, recorded_at=42, complete=False, evidence="provider_reported",
            items=[FRAME], next_cursor=None)
GRAPH = dict(SCOPE, scope="demand")
META = dict(GRAPH, complete=False, evidence="provider_reported", cache_coverage="covered",
            truncated=False, next_cursor=None)
EDGE = dict(FRAME, block_number=41, block_hash=BLOCK, trace_depth=1, source="trace_filter",
            parent_evidence_id=None, recorded_at=42)
del EDGE["hash"], EDGE["height"]
JOB = "123456789012345678901234"
PENDING = dict(job_id=JOB, state="queued", retry_after_seconds=2)


def response(body, status=200, **headers):
    return Mock(status_code=status, json=Mock(return_value=body), headers=headers)


class DemandTests(unittest.TestCase):
    def setUp(self):
        def enable(patch_):
            value = patch_.start()
            self.addCleanup(patch_.stop)
            return value
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        enable(patch("decentralised_art_mcp.artifacts.DEFAULT_ARTIFACT_ROOT", root.name))
        enable(patch.dict(os.environ, DCN_CONTRACTS_URL=URL, DCN_CONTRACTS_API_KEY=KEY,
                          DCN_EVM_CHAIN_ID="1", DCN_EVM_PROJECT="fixture", DCN_EVM_TEST_ONLY="",
                          API_BASE="http://127.0.0.1:18787/chain"))
        self.http = enable(patch("requests.Session.request", autospec=True))
        self.registry, _ = build_registries()

    def call(self, tool, args, *, ok=True):
        result = self.registry.invoke("core.evm_" + tool, args)
        self.assertEqual(result["ok"], ok, result.get("error"))
        if not ok:
            self.assertNotEqual(result["error"]["code"], "internal_tool_error")
            self.assertNotIn(KEY, json.dumps(result))
            return result["error"]
        return result["data"]

    def test_cache_first_pagination_and_bounds(self):
        self.http.side_effect = [response(dict(PAGE, next_cursor="next")), response(PAGE)]
        first = self.call("demand", SCOPE)
        second = self.call("demand", dict(SCOPE, cursor=first["next_cursor"]))
        self.assertEqual(second, PAGE)
        self.assertEqual(self.http.call_count, 2)
        for invocation in self.http.call_args_list:
            session, method, url = invocation.args
            self.assertEqual((method, url), ("GET", URL + "/demand"))
            self.assertFalse(session.trust_env)
            self.assertFalse(invocation.kwargs["allow_redirects"])
            self.assertEqual(session.headers["X-DCN-Project"], "fixture")
            self.assertEqual(session.headers["X-DCN-Contracts-Key"], KEY)
        self.assertEqual(self.http.call_args.kwargs["params"], dict(SCOPE, cursor="next"))

    def test_miss_never_spends_and_errors_are_sanitized(self):
        for status, reason, hint in ((404, "not_indexed", "core.evm_demand_start"),
                                     (409, "stale_cursor", "without cursor"),
                                     (403, "forbidden", "credential"),
                                     (413, "trace_limit", "Narrow"),
                                     (429, "rpc_quota_exceeded", "budget")):
            self.http.return_value = response(dict(code=reason, message=KEY), status)
            error = self.call("demand", SCOPE, ok=False)
            self.assertEqual(error["details"]["reason"], reason)
            self.assertIn(hint, error["message"])
            self.assertEqual(self.http.call_args.args[1], "GET")
        self.assertEqual(self.http.call_count, 5)
        self.http.return_value = response(dict(code="rpc_rate_limited", retry_after_seconds=2),
                                          429, **{"Retry-After": "120"})
        error = self.call("demand_status", {"job_id": JOB}, ok=False)
        self.assertEqual(error["details"]["retry_after_seconds"], 120)

    def test_single_block_and_outgoing_filter(self):
        body = dict(PAGE, source="trace_block", from_block=41)
        self.http.return_value = response(body)
        params = dict(chain_id=1, height=41, method="trace_block")
        self.assertEqual(self.call("demand", params), body)
        self.assertEqual(self.call("demand", dict(params, address=B, direction="out", tx_hash=TX)), body)
        self.call("demand", dict(params, address=A, direction="out"), ok=False)
        self.http.return_value = response(dict(META, address=B, direction="out", edges=[EDGE]))
        result = self.call("dependencies", dict(GRAPH, address=B, direction="out"))
        self.assertEqual(result["edges"][0]["to"], A)
        self.assertEqual(self.http.call_args.kwargs["params"]["direction"], "out")

    def test_scope_and_pending_state_cannot_be_substituted(self):
        self.http.return_value = response(PENDING, 202)
        self.call("demand", SCOPE, ok=False)
        self.http.return_value = response(dict(PENDING, state="done"), 202)
        self.call("demand_status", {"job_id": PENDING["job_id"]}, ok=False)
        self.http.return_value = response(dict(META, edges=[]))
        self.call("dependencies", {"chain_id": 1, "address": A, "direction": "in"}, ok=False)
        self.http.return_value = response(dict(chain_id=1, address=A, direction="in", edges=[], truncated=False))
        self.call("dependencies", GRAPH, ok=False)

    def test_reject_invalid_or_unauthorized_requests_before_http(self):
        for changes in ({"height": 40}, {"to_block": 39}, {"to_block": 2088}, {"chain_id": 2},
                        {"method": "trace_block"}, {"refresh": True}, {"token": KEY},
                        {"allow_rpc": True}, {"limit": 501}, {"job_id": JOB}):
            self.call("demand", dict(SCOPE, **changes), ok=False)
        for params in ({"height": 1, "chain_id": 1, "direction": "in"},
                       {"height": 1, "chain_id": 1, "method": "trace_filter"}):
            self.call("demand", params, ok=False)
        for changes in ({}, {"allow_rpc": False}, {"allow_rpc": True, "async": False},
                        {"allow_rpc": True, "cursor": "token"}):
            self.call("demand_start", dict(SCOPE, **changes), ok=False)
        self.call("demand_status", {"job_id": JOB, "chain_id": 1}, ok=False)
        for changes in ({"strict": True}, {"kind": "access"}, {"offset": 1}):
            self.call("observations", dict(GRAPH, **changes), ok=False)
        for changes in ({"strict": False}, {"at_block": 41}, {"history": True}, {"to_block": 2100}):
            self.call("dependencies", dict(GRAPH, **changes), ok=False)
        self.call("dependencies", SCOPE, ok=False)
        self.http.assert_not_called()

    def test_start_then_single_poll_then_checked_page(self):
        running = dict(PENDING, state="running")
        checked = dict(PAGE, checked=True, cache_hit=False, next_cursor="next")
        self.http.side_effect = [response(PENDING, 202), response(running, 202), response(checked)]
        job = self.call("demand_start", dict(SCOPE, allow_rpc=True, refresh=True))
        self.assertEqual(job, PENDING)
        self.assertEqual(self.http.call_args.args[1:], ("POST", URL + "/demand"))
        self.assertEqual(self.http.call_args.kwargs["json"], {**SCOPE, "async": True, "refresh": True})
        query = {"job_id": job["job_id"]}
        self.assertEqual(self.call("demand_status", query), running)
        self.assertEqual(self.http.call_args.kwargs["params"], query)
        self.assertEqual(self.call("demand_status", query), checked)
        self.assertEqual([x.args[1] for x in self.http.call_args_list], ["POST", "GET", "GET"])

    def test_wrong_job_or_network_and_failed_post_are_not_replayed(self):
        query = {"job_id": JOB}
        self.http.return_value = response(dict(PENDING, job_id="other"), 202)
        self.call("demand_status", query, ok=False)
        self.http.return_value = response(dict(PAGE, checked=True, chain_id=31337))
        self.call("demand_status", query, ok=False)
        self.http.side_effect = requests.Timeout(KEY)
        error = self.call("demand_start", dict(SCOPE, allow_rpc=True), ok=False)
        self.assertIn("unknown", error["message"])
        self.assertEqual(self.http.call_count, 3)

    def test_reports_match_the_requested_scope(self):
        for bad in (dict(PAGE, checked=True), dict(PAGE, from_block=39), dict(PAGE, evidence="confirmed"),
                    dict(PAGE, complete=True), dict(PAGE, anchor_hash=ID), dict(PAGE, chain_id=2),
                    dict(PAGE, items=[dict(FRAME, height=39)]), dict(PAGE, items=[dict(FRAME, to=B)]),
                    dict(PAGE, items=[dict(FRAME, evidence_id="bad")])):
            self.http.return_value = response(bad)
            self.call("demand", SCOPE, ok=False)
        self.http.return_value = response(PAGE)
        self.call("demand", dict(SCOPE, tx_hash=ID), ok=False)

    def test_offline_edges_and_observations_share_identity(self):
        self.http.return_value = response(dict(META, edges=[EDGE], truncated=True, next_cursor="abc"))
        result = self.call("dependencies", dict(GRAPH, depth=1, limit=1))
        self.assertEqual(result["next_cursor"], "abc")
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/dependencies/" + A))
        self.assertNotIn("address", self.http.call_args.kwargs["params"])
        self.http.return_value = response(dict(META, edges=[]))
        self.assertEqual(self.call("dependencies", dict(GRAPH, cursor="abc"))["edges"], [])
        self.http.return_value = response(dict(META, items=[FRAME], kind="call"))
        observed = self.call("observations", GRAPH)
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/observations/" + A))
        self.assertEqual(observed["items"][0]["evidence_id"], result["edges"][0]["evidence_id"])
        self.call("observations", SCOPE, ok=False)
        self.http.return_value = response(dict(META, depth=2, edges=[dict(EDGE, depth=2, to=B, parent_evidence_id=TX)]))
        self.call("dependencies", GRAPH, ok=False)
        self.assertEqual(self.call("dependencies", dict(GRAPH, depth=2))["edges"][0]["parent_evidence_id"], TX)

    def test_capabilities_no_rpc_and_chain_pin(self):
        caps = dict(chain_id=1, project="fixture", scopes=["read"], read_only=True, compile=False,
                    simulate=False, relay=False, events=False, cache_read_limit=32, cache_queue_ms=1000,
                    graph=dict(demand=True, complete=False, quality=True, trace_reference_configured=True),
                    demand=dict(submit=False, cached_read=True, history=False, cancel=False,
                                idempotency=True, retention_seconds=86400, result_cache_bytes=67108864,
                                max_history_jobs=50000, max_request_receipts=100000, max_range_blocks=2048,
                                max_page_size=500, max_active=32, max_per_client=8, limits=["max_rpc_calls"],
                                restart="resume_undispatched_only"))
        self.http.side_effect = [response(caps), response(dict(caps, chain_id=31337))]
        self.assertEqual(self.call("capabilities", {}), caps)
        self.assertEqual(self.http.call_args.args[1:], ("GET", URL + "/capabilities"))
        self.call("capabilities", {}, ok=False)

    def test_quality_scoped_reports(self):
        sample = dict(address=A, block_number=41, block_hash=BLOCK, recorded_at=42, kind="eip1967",
                      beacon=None, implementation=B, changed=None)
        quality = dict(from_block=40, to_block=41, covered_blocks=2, dual_blocks=1, missing_ranges=[],
                       last_checked_at=42, proxy_history=[sample], truncated=False,
                       static_edges=[{"from": B, "to": A, "kind": "link", "source": "PUSH20", "block_number": 40},
                                     {"from": B, "to": A, "kind": "source", "source": "catalogue:getter",
                                      "block_number": 30, "end_block": None, "block_hash": BLOCK}],
                       sources=[dict(address=A, origin="solc_metadata", license="MIT", source_hash=TX),
                                dict(address=B, origin="unknown", license=None, source_hash=None)])
        graph = dict(META, quality=quality, edges=[dict(EDGE, trace_verification="dual")])
        query = dict(GRAPH, quality=True)
        for args in (dict(chain_id=1, address=A, quality=True), dict(SCOPE, quality=True)):
            self.call("dependencies", args, ok=False)
        self.call("observations", query, ok=False)
        self.http.assert_not_called()
        self.http.return_value = response(graph)
        self.assertEqual(self.call("dependencies", query), graph)
        self.assertEqual(self.http.call_args.kwargs["params"]["quality"], "true")
        for change in (dict(edges=[EDGE]), dict(quality=dict(quality, dual_blocks=3)),
                       dict(quality=dict(quality, proxy_history=[dict(sample, address=B)])),
                       dict(quality=dict(quality, missing_ranges=[dict(from_block=40, to_block=40)])),
                       dict(quality=dict(quality, static_edges=[{"from": A, "to": B}])), dict(quality=None)):
            self.http.return_value = response(dict(graph, **change))
            self.call("dependencies", query, ok=False)
        large = dict(graph, quality=dict(quality, sources=quality["sources"] * 65))
        self.http.return_value = response(large)
        summary = self.call("dependencies", query)["quality_summary"]
        self.assertEqual(summary["dual_blocks"], 1)
        self.assertEqual(summary["list_lengths"]["sources"], 130)
        self.assertTrue(all(call.args[1] == "GET" for call in self.http.call_args_list))

    def test_verification_and_proxy_require_explicit_start(self):
        paid = dict(SCOPE, verify_traces=True, proxy_address=A, idempotency_key="key-1",
                    max_rpc_calls=30, max_rpc_cu=1500)
        for key in ("verify_traces", "proxy_address", "idempotency_key", "max_rpc_calls", "max_rpc_cu"):
            self.call("demand", dict(SCOPE, **{key: paid[key]}), ok=False)
        self.call("demand_start", paid, ok=False)
        self.call("demand_start", dict(paid, proxy_address="bad", allow_rpc=True), ok=False)
        self.http.assert_not_called()
        self.http.return_value = response(dict(PAGE, checked=True, trace_verification="dual"))
        result = self.call("demand_start", dict(paid, allow_rpc=True))
        self.assertEqual(result["trace_verification"], "dual")
        self.assertEqual(self.http.call_args.kwargs["json"], {**paid, "async": True})
        self.http.return_value = response(dict(PAGE, checked=True, trace_verification="single"))
        self.call("demand_start", dict(paid, allow_rpc=True), ok=False)

    def test_verification_errors_retain_job_retry_and_reason(self):
        for status, reason in ((409, "trace_disagreement"), (503, "trace_reference_unavailable"),
                               (429, "rpc_quota_exceeded")):
            self.http.return_value = response(dict(code=reason, message=KEY, retry_after_seconds=9),
                                              status, **{"Retry-After": "3", "X-DCN-Job-Id": JOB})
            error = self.call("demand_status", {"job_id": JOB}, ok=False)
            self.assertEqual(error["details"], dict(operation="GET_contractDemand", job_id=JOB,
                                                   status_code=status, reason=reason, retry_after_seconds=9))
        self.assertEqual(self.http.call_count, 3)

    def test_large_pages_retain_coverage_and_can_be_read_locally(self):
        items = [dict(FRAME, evidence_id=f"0x{i:064x}", trace_address=[i]) for i in range(50)]
        self.http.return_value = response(dict(PAGE, items=items, next_cursor="next"))
        result = self.call("demand", SCOPE)
        self.assertTrue(result["saved"])
        for field in ("evidence", "cache_hit", "checked", "complete", "recorded_at", "anchor_hash"):
            self.assertEqual(result[field], PAGE[field])
        self.assertEqual(result["next_cursor"], "next")
        self.call("result", {"result_id": result["result_id"]})
        self.http.assert_called_once()

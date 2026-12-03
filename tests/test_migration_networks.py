import unittest

from migration_networks import network_overlay, plan_routes, patched_run_script
from migration_preflight import PreflightError


def entry(networks, running=True):
    return {"running": running, "networks": {name: {"Aliases": aliases} for name, aliases in networks.items()}}


class ModelNetworkTests(unittest.TestCase):
    def test_prefers_original_network_and_preserves_port(self):
        endpoints = [("glowlink-aiproxy", "model", 8000), ("glowlink-app", "other", 8001)]
        containers = {"old-proxy": entry({"shared": []}), "old-app": entry({"shared": []}),
                      "llm": entry({"shared": ["model"]}), "different": entry({"elsewhere": ["model"]}),
                      "other": entry({"shared": []}, running=False)}
        rows = plan_routes(endpoints, containers, {"glowlink-aiproxy": "old-proxy", "glowlink-app": "old-app"},
                           {"old-proxy", "old-app"})
        self.assertEqual((rows[0]["network"], rows[0]["port"]), ("shared", 8000))
        self.assertEqual(rows[1]["status"], "service_offline")

    def test_requires_explicit_network_for_same_name(self):
        endpoint = [("glowlink-app", "model", 8000)]
        containers = {"old": entry({"a": [], "b": []}), "one": entry({"a": ["model"]}),
                      "two": entry({"b": ["model"]})}
        self.assertEqual(plan_routes(endpoint, containers, {"glowlink-app": "old"}, set())[0]["status"], "ambiguous")
        self.assertEqual(plan_routes(endpoint, containers, {"glowlink-app": "old"}, set(), ["b"])[0]["provider"], "two")
        self.assertEqual(plan_routes(endpoint, containers, {"glowlink-app": "old"}, {"one", "two"})[0]["status"],
                         "stops_with_legacy")

    def test_refuses_alias_collision_when_two_networks_must_be_joined(self):
        endpoints = [("glowlink-app", "one", 8000), ("glowlink-app", "two", 8000)]
        containers = {"old": entry({"a": [], "b": []}), "one": entry({"a": []}),
                      "two": entry({"b": []}), "spoof": entry({"b": ["one"]})}
        with self.assertRaises(PreflightError):
            plan_routes(endpoints, containers, {"glowlink-app": "old"}, set(), ["a"])

    def test_overlay_adds_only_the_calling_service(self):
        compose = {"networks": {"data": {}}, "services": {"glowlink-aiproxy": {"networks": {"data": {}}}}}
        result = network_overlay([{"caller": "glowlink-aiproxy", "network": "shared"}], compose)
        self.assertEqual(result, {"networks": {"jianmen_model_1": {"external": True, "name": "shared"}},
                                  "services": {"glowlink-aiproxy": {"networks": {"jianmen_model_1": {}}}}})
        with self.assertRaises(PreflightError):
            patched_run_script("docker compose up\n")

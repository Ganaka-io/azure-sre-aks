"""Exercise incident scripts with recording CLIs; never connect to a real cluster."""

import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ScenarioTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        directory = Path(self.directory.name)
        self.calls = directory / "calls.jsonl"
        stub = directory / "cli"
        stub.write_text(f"#!{sys.executable}\n" + """
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
with open(os.environ["CALLS"], "a") as log:
    log.write(json.dumps([name, *sys.argv[1:]]) + "\\n")
if name == "azd":
    print("AZURE_SUBSCRIPTION_ID=test")
    print("RESOURCE_GROUP=test")
    print("AZURE_AKS_CLUSTER_NAME=test")
    print("SERVICE_CATALOG_IMAGE_NAME=test:baseline")
    print("SQL_SERVER=test.database.windows.net")
    print("SQL_SERVER_NAME=test")
    print("SQL_DATABASE=orders")
    print("ORDERS_IDENTITY_CLIENT_ID=00000000-0000-0000-0000-000000000001")
elif name == "az" and sys.argv[1:3] == ["aks", "show"]:
    print("/test/outbound-ip")
elif name == "az" and sys.argv[1:4] == ["network", "public-ip", "show"]:
    print("198.51.100.1")
elif name == "db-python" and any(arg.endswith("database.py") for arg in sys.argv):
    sys.exit(int(os.environ.get("BOOTSTRAP_FAIL", "0")))
elif name == "kubectl" and "create" in sys.argv and "pdb" in sys.argv:
    print('{"apiVersion":"policy/v1","kind":"PodDisruptionBudget","metadata":{"name":"orders"},"spec":{"minAvailable":1,"selector":{"matchLabels":{"app":"orders"}}}}')
elif name == "kubectl" and sys.argv[1:3] == ["get", "crd"]:
    if os.environ.get("CRD_FAIL"):
        print("CRD access denied", file=sys.stderr)
        sys.exit(1)
    print("customresourcedefinition.apiextensions.k8s.io/podmonitors.azmonitoring.coreos.com")
elif name == "kubectl" and "apply" in sys.argv:
    if "-f" in sys.argv and sys.argv[sys.argv.index("-f") + 1] != "-":
        sys.exit(int(os.environ.get("APPLY_FAIL", "0")))
    json.load(sys.stdin)
""")
        stub.chmod(0o755)
        for name in ("az", "azd", "kubectl", "db-python"):
            (directory / name).symlink_to(stub)
        self.env = {**os.environ, "PATH": f"{directory}:{os.environ['PATH']}", "CALLS": str(self.calls)}

    def run_scenario(self, name, state=None):
        self.calls.write_text("")
        subprocess.run(["bash", str(ROOT / "scripts/scenario.sh"), name, *([state] if state else [])],
                       env=self.env, check=True, capture_output=True, text=True)
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def patches(self, calls, kind, name):
        return [json.loads(call[call.index("-p") + 1]) for call in calls
                if call[0] == "kubectl" and call[3:6] == ["patch", kind, name]]

    def test_runtime_incidents_enable_and_disable_all_dependencies(self):
        for name in ("slow-query", "sql-blocking", "pool-exhaustion", "retry-storm"):
            for state, enabled in (("on", "true"), ("off", "false")):
                with self.subTest(scenario=name, state=state):
                    calls = self.run_scenario(name, state)
                    self.assertEqual(self.patches(calls, "configmap", "orders-faults"), [{"data": {name: enabled}}])
                    if name == "retry-storm":
                        self.assertEqual(self.patches(calls, "configmap", "catalog-faults"),
                                         [{"data": {"latency-ms": "800" if state == "on" else "0"}}])

    def test_availability_regression_and_reset_restore_same_baseline(self):
        on = self.run_scenario("availability", "on")
        self.assertEqual(self.patches(on, "deployment", "orders")[0]["spec"]["replicas"], 1)
        off = self.run_scenario("availability", "off")
        reset = self.run_scenario("reset")
        baseline = self.patches(off, "deployment", "orders")
        self.assertEqual(self.patches(reset, "deployment", "orders"), baseline)
        self.assertEqual(baseline[0]["spec"]["replicas"], 2)
        self.assertTrue(baseline[0]["spec"]["template"]["spec"]["topologySpreadConstraints"])
        self.assertTrue(any("create" in call and "pdb" in call for call in off))
        flags = self.patches(reset, "configmap", "orders-faults")[0]["data"]
        self.assertEqual(set(flags), {"slow-query", "sql-blocking", "pool-exhaustion", "retry-storm"})
        self.assertEqual(set(flags.values()), {"false"})

    def test_capacity_incidents_revert_cpu_and_hpa_configuration(self):
        for state, ceiling in (("on", 1), ("off", 3)):
            calls = self.run_scenario("hpa-cap", state)
            self.assertEqual(self.patches(calls, "hpa", "catalog"), [{"spec": {"maxReplicas": ceiling}}])
        for state, request, limit in (("on", "20m", "20m"), ("off", "100m", "250m")):
            calls = self.run_scenario("cpu-throttle", state)
            resources = next(call for call in calls if "resources" in call)
            self.assertIn(f"--requests=cpu={request}", resources)
            self.assertIn(f"--limits=cpu={limit}", resources)

    def test_prometheus_scenarios_toggle_catalog_faults_and_reset_clears_all(self):
        for name, key, values in (("error-rate", "error-percent", ("30", "0")),
                                  ("scrape-down", "metrics-fail", ("true", "false"))):
            for state, value in zip(("on", "off"), values):
                with self.subTest(scenario=name, state=state):
                    calls = self.run_scenario(name, state)
                    self.assertEqual(self.patches(calls, "configmap", "catalog-faults"), [{"data": {key: value}}])
        manifest = (ROOT / "src/catalog/manifests/catalog.tmpl.yaml").read_text().split("---")[0]
        defaults = dict(re.findall(r'^  ([\w-]+): "([^"]*)"$', manifest, re.M))
        reset = self.patches(self.run_scenario("reset"), "configmap", "catalog-faults")[0]["data"]
        self.assertEqual(reset, defaults)

    def test_load_bounds_fail_before_any_cloud_tool_is_invoked(self):
        for settings in ({"CONCURRENCY": "17"}, {"CONCURRENCY": "0"}, {"DURATION": "3601"}, {"DURATION": "invalid"}):
            with self.subTest(settings=settings):
                self.calls.write_text("")
                result = subprocess.run(["bash", str(ROOT / "scripts/load.sh")],
                                        env={**self.env, **settings}, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls.read_text(), "")

    def test_bootstrap_removes_operator_firewall_rule_even_on_failure(self):
        for failed in ("0", "1"):
            self.calls.write_text("")
            result = subprocess.run(
                ["bash", str(ROOT / "scripts/init-db.sh"), "203.0.113.10"],
                env={**self.env, "PYTHON": str(Path(self.directory.name) / "db-python"), "BOOTSTRAP_FAIL": failed},
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, int(failed), result.stderr)
            calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
            creates = [call for call in calls if call[1:5] == ["sql", "server", "firewall-rule", "create"]]
            deletes = [call for call in calls if call[1:5] == ["sql", "server", "firewall-rule", "delete"]]
            self.assertEqual(len(creates), 2)
            self.assertEqual(len(deletes), 1)
            self.assertTrue(deletes[0][deletes[0].index("-n") + 1].startswith("schema-operator-"))
            self.assertNotIn("0.0.0.0", json.dumps(creates))

    def test_monitoring_hook_waits_for_crd_and_surfaces_failures(self):
        for settings in ({}, {"CRD_FAIL": "1"}, {"APPLY_FAIL": "1"}):
            with self.subTest(settings=settings):
                self.calls.write_text("")
                result = subprocess.run(["bash", str(ROOT / "scripts/configure-monitoring.sh")],
                                        env={**self.env, **settings}, capture_output=True, text=True)
                calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
                self.assertEqual(result.returncode, 1 if settings else 0, result.stderr)
                if "CRD_FAIL" in settings:
                    self.assertIn("CRD access denied", result.stderr)
                    self.assertFalse(any("apply" in call for call in calls))
                else:
                    wait = next(i for i, call in enumerate(calls) if "wait" in call)
                    apply = next(i for i, call in enumerate(calls) if "apply" in call)
                    self.assertLess(wait, apply)
                    self.assertIn("infra/k8s/ama-metrics-settings-configmap.yaml", calls[apply])


if __name__ == "__main__":
    unittest.main()

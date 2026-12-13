import importlib.util
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
import yaml

from test_orders import frontend, orders

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("catalog", ROOT / "src/catalog/main.py")
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)


class MetricsTests(unittest.TestCase):
    def samples(self, client):
        response = client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.headers["content-type"])
        return [sample for family in text_string_to_metric_families(response.text)
                for sample in family.samples]

    def test_all_services_expose_request_counters_and_latency(self):
        cases = (
            (catalog, "/products", patch.object(catalog, "_maybe_delay")),
            (frontend, "/", patch.object(frontend.requests, "request")),
            (orders, "/orders", patch.object(orders.store, "get", return_value="[]")),
        )
        for module, path, mock in cases:
            with self.subTest(service=module.app.title), mock, \
                    patch.object(orders.database, "fault", return_value=False):
                client = TestClient(module.app)
                self.assertEqual(client.get(path).status_code, 200)
                samples = self.samples(client)
                counter = next(s for s in samples if s.name == "http_requests_total"
                               and s.labels["handler"] == path and s.labels["status"] == "2xx")
                self.assertGreaterEqual(counter.value, 1)
                self.assertTrue(any(s.name == "http_request_duration_seconds_count"
                                    and s.labels["handler"] == path and s.value >= 1 for s in samples))
                client.get("/health")
                client.get("/metrics")
                self.assertFalse(any(s.labels.get("handler") in ("/health", "/ready", "/metrics")
                                     for s in self.samples(client)))

    def test_dynamic_routes_are_grouped_and_server_errors_are_recorded(self):
        client = TestClient(catalog.app)
        with patch.object(catalog, "_maybe_delay"):
            self.assertEqual(client.get("/products/sku-001").status_code, 200)
            self.assertEqual(client.get("/products/not-a-product").status_code, 404)
        counters = [s for s in self.samples(client) if s.name == "http_requests_total"]
        self.assertTrue(any(s.labels["handler"] == "/products/{product_id}"
                            and s.labels["status"] == "4xx" for s in counters))
        self.assertFalse(any("sku-001" in str(s.labels) or "not-a-product" in str(s.labels)
                             for s in counters))
        client = TestClient(frontend.app)
        with patch.object(frontend.requests, "request", side_effect=frontend.requests.ConnectionError("down")), \
                self.assertLogs("contoso", "ERROR"):
            self.assertEqual(client.get("/api/products").status_code, 502)
        self.assertTrue(any(s.name == "http_requests_total" and s.labels["status"] == "5xx"
                            and s.value >= 1 for s in self.samples(client)))

    def test_catalog_faults_drive_error_ratio_and_scrape_failures(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(catalog, "FAULTS_DIR", Path(directory)), \
                patch.object(catalog, "_maybe_delay"):
            client = TestClient(catalog.app)
            (Path(directory) / "error-percent").write_text("100")
            with self.assertLogs("contoso", "ERROR"):
                self.assertEqual(client.get("/products").status_code, 500)
            self.assertTrue(any(s.name == "http_requests_total" and s.labels["handler"] == "/products"
                                and s.labels["status"] == "5xx" for s in self.samples(client)))
            (Path(directory) / "error-percent").write_text("0")
            (Path(directory) / "metrics-fail").write_text("true")
            self.assertEqual(client.get("/metrics").status_code, 503)
            self.assertEqual(client.get("/products").status_code, 200)
            (Path(directory) / "metrics-fail").write_text("false")
            self.assertEqual(client.get("/metrics").status_code, 200)

    def test_podmonitors_select_only_their_service_and_named_port(self):
        for service in ("catalog", "orders", "frontend"):
            with self.subTest(service=service):
                text = (ROOT / f"src/{service}/manifests/{service}.tmpl.yaml").read_text()
                documents = list(yaml.safe_load_all(re.sub(r"\{\{.*?\}\}", "test", text)))
                deployment = next(d for d in documents if d["kind"] == "Deployment"
                                  and d["metadata"]["name"] == service)
                monitor = next(d for d in documents if d["kind"] == "PodMonitor")
                self.assertEqual(monitor["apiVersion"], "azmonitoring.coreos.com/v1")
                selector = monitor["spec"]["selector"]["matchLabels"]
                labels = deployment["spec"]["template"]["metadata"]["labels"]
                self.assertTrue(all(labels.get(key) == value for key, value in selector.items()))
                endpoint = monitor["spec"]["podMetricsEndpoints"][0]
                ports = deployment["spec"]["template"]["spec"]["containers"][0]["ports"]
                self.assertTrue(any(p["name"] == endpoint["port"] and p["containerPort"] == 8000
                                    for p in ports))
                if service == "orders":
                    redis = next(d for d in documents if d["kind"] == "Deployment"
                                 and d["metadata"]["name"] == "redis")
                    self.assertFalse(all(redis["spec"]["template"]["metadata"]["labels"].get(k) == v
                                         for k, v in selector.items()))

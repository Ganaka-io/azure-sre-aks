import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from azure.core.exceptions import ClientAuthenticationError
import redis
from sqlalchemy.exc import OperationalError, TimeoutError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src/orders"))
os.environ.setdefault("REDIS_HOST", "localhost")
os.environ.pop("APPLICATIONINSIGHTS_CONNECTION_STRING", None)
import database
import main as orders

spec = importlib.util.spec_from_file_location("frontend", ROOT / "src/frontend/main.py")
frontend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(frontend)


class OrdersTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environment = patch.dict(os.environ, {"FAULTS_DIR": self.directory.name})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        for name in ("slow-query", "sql-blocking", "pool-exhaustion", "retry-storm"):
            self.flag(name, False)
        self.record = {"id": "order-1", "product_id": "sku-002", "quantity": 2, "total": 90.0}
        self.row = {"Id": "order-1", "ProductId": "sku-002", "Quantity": 2, "Total": 90}
        self.cache = patch.object(orders, "store")
        self.store = self.cache.start()
        self.addCleanup(self.cache.stop)
        self.store.get.return_value = None

    def flag(self, name, enabled):
        (Path(self.directory.name) / name).write_text("true" if enabled else "false")

    def product_response(self):
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": "sku-002", "name": "Hoodie", "price": 45}
        return response

    def test_create_commits_to_sql_and_invalidates_cache(self):
        response = self.product_response()
        with patch.object(orders.requests, "get", return_value=response), \
                patch.object(database, "save_order") as save:
            result = orders.create_order(orders.OrderRequest(product_id="sku-002", quantity=2))
        self.assertEqual(result["total"], 90)
        save.assert_called_once_with(result, "Hoodie")
        response.json.assert_called_once_with()
        self.store.delete.assert_called_once_with("orders:recent")

    def test_unknown_product_does_not_write_or_invalidate(self):
        response = MagicMock(status_code=404)
        response.json.return_value = {"detail": "Product not found"}
        with patch.object(orders.requests, "get", return_value=response) as get, \
                patch.object(database, "save_order") as save, self.assertRaises(HTTPException) as error:
            orders.create_order(orders.OrderRequest(product_id="sku-999", quantity=1))
        self.assertEqual(error.exception.status_code, 404)
        get.assert_called_once()
        response.json.assert_not_called()
        save.assert_not_called()
        self.store.delete.assert_not_called()

    def test_bad_catalog_status_is_unavailable_without_side_effects(self):
        for status in (500, 403):
            response = MagicMock(status_code=status)
            with self.subTest(status=status), \
                    patch.object(orders.requests, "get", return_value=response) as get, \
                    patch.object(database, "save_order") as save, \
                    self.assertLogs("contoso", "ERROR"), self.assertRaises(HTTPException) as error:
                orders.create_order(orders.OrderRequest(product_id="sku-002", quantity=1))
            self.assertEqual(error.exception.status_code, 503)
            get.assert_called_once()
            response.json.assert_not_called()
            save.assert_not_called()
            self.store.delete.assert_not_called()

    def test_frontend_forwards_unknown_product_status(self):
        response = MagicMock(status_code=404)
        response.json.return_value = {"detail": "Product not found"}
        with patch.object(frontend.requests, "request", return_value=response):
            result = frontend.create_order({"product_id": "sku-999", "quantity": 1})
        self.assertEqual(result.status_code, 404)
        self.assertEqual(json.loads(result.body), {"detail": "Product not found"})

    def test_cache_failure_does_not_fail_committed_checkout(self):
        self.store.delete.side_effect = redis.ConnectionError("cache down")
        with patch.object(orders.requests, "get", return_value=self.product_response()), \
                patch.object(database, "save_order") as save, self.assertLogs("contoso", "ERROR"):
            result = orders.create_order(orders.OrderRequest(product_id="sku-002", quantity=2))
        self.assertEqual(result["total"], 90)
        save.assert_called_once()

    def test_sql_failure_never_reports_checkout_success(self):
        with patch.object(orders.requests, "get", return_value=self.product_response()), \
                patch.object(database, "save_order", side_effect=OperationalError("insert", {}, Exception())), \
                self.assertLogs("contoso", "ERROR"), self.assertRaises(HTTPException) as error:
            orders.create_order(orders.OrderRequest(product_id="sku-002", quantity=2))
        self.assertEqual(error.exception.status_code, 503)
        self.store.delete.assert_not_called()

    def test_cache_hit_skips_sql(self):
        self.store.get.return_value = json.dumps([self.record])
        with patch.object(database, "recent_orders") as read:
            self.assertEqual(orders.list_orders(), [self.record])
        read.assert_not_called()

    def test_cache_outage_reads_durable_orders(self):
        self.store.get.side_effect = redis.ConnectionError("cache down")
        with patch.object(database, "recent_orders", return_value=[self.record]), \
                self.assertLogs("contoso", "ERROR"):
            self.assertEqual(orders.list_orders(), [self.record])

    def test_pool_scenario_bypasses_cache(self):
        self.flag("pool-exhaustion", True)
        with patch.object(database, "recent_orders", return_value=[self.record]) as read:
            self.assertEqual(orders.list_orders(), [self.record])
        read.assert_called_once()
        self.store.get.assert_not_called()

    def test_pool_timeout_becomes_explicit_unavailable(self):
        with patch.object(database, "recent_orders", side_effect=TimeoutError("pool exhausted")), \
                self.assertLogs("contoso", "ERROR"), self.assertRaises(HTTPException) as error:
            orders.list_orders()
        self.assertEqual(error.exception.status_code, 503)
        self.store.setex.assert_not_called()

    def test_catalog_retries_are_opt_in_and_bounded(self):
        for enabled, expected in ((False, 1), (True, 4)):
            self.flag("retry-storm", enabled)
            with self.subTest(enabled=enabled), \
                    patch.object(orders.requests, "get", side_effect=orders.requests.Timeout("slow")) as get, \
                    patch.object(orders.time, "sleep"), patch.object(database, "save_order") as save, \
                    self.assertLogs("contoso", "ERROR"), self.assertRaises(HTTPException) as error:
                orders.create_order(orders.OrderRequest(product_id="sku-002", quantity=2))
            self.assertEqual(get.call_count, expected)
            self.assertEqual(error.exception.status_code, 503)
            save.assert_not_called()

    def test_report_modes_and_runtime_reset(self):
        connection = MagicMock()
        connection.execute.return_value.mappings.return_value.all.return_value = [self.row] * 50
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        for enabled, statements in ((False, 1), (True, 51), (False, 1)):
            self.flag("slow-query", enabled)
            connection.reset_mock()
            with patch.object(database, "engine", engine):
                result = database.report("Demo")
            self.assertEqual(result["sql_statements"], statements)
            self.assertEqual(connection.execute.call_count, statements)
            self.assertEqual(len(result["orders"]), 50)
            self.assertGreaterEqual(result["elapsed_ms"], 0)

    def test_search_is_bound_not_interpolated(self):
        connection = MagicMock()
        connection.execute.return_value.mappings.return_value.all.return_value = []
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value = connection
        for enabled in (False, True):
            self.flag("slow-query", enabled)
            with patch.object(database, "engine", engine):
                database.report("'; DROP TABLE Orders;--")
            statement, parameters = connection.execute.call_args.args
            self.assertNotIn("DROP TABLE", str(statement))
            self.assertIn("DROP TABLE".lower(), parameters["pattern"].lower())

    def test_sql_readiness_is_not_liveness(self):
        for failure in (TimeoutError("pool full"), ClientAuthenticationError("identity unavailable")):
            engine = MagicMock()
            engine.connect.side_effect = failure
            with patch.object(database, "engine", engine), self.assertLogs("contoso", "ERROR"), \
                    self.assertRaises(HTTPException) as error:
                orders.ready()
            self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(orders.health(), {"status": "healthy"})

    def test_invalid_fault_configuration_is_explicit(self):
        (Path(self.directory.name) / "slow-query").write_text("tru")
        with self.assertLogs("contoso", "ERROR"), self.assertRaises(ValueError):
            database.report("Demo")

    def test_gateway_forwards_report_filter_as_parameter(self):
        with patch.object(frontend, "_call") as call:
            frontend.orders_report("Hoodie")
        call.assert_called_once_with("GET", f"{frontend.ORDERS_URL}/reports/orders", params={"prefix": "Hoodie"})

    def test_seed_bounds_fail_before_sql_connection(self):
        for count in ("-1", "100001"):
            result = subprocess.run(
                [sys.executable, database.__file__, "--client-id", "unused", "--seed", count],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("--seed must be between 0 and 100000", result.stderr)


if __name__ == "__main__":
    unittest.main()

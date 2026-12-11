"""Optional real SQL Server checks against a disposable, pre-created test database."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import pyodbc
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, TimeoutError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/orders"))
import database


@unittest.skipUnless(os.getenv("TEST_SQL_CONNECTION_STRING"), "Disposable SQL test database not configured")
class SqlIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(
            "mssql+pyodbc://",
            creator=lambda: pyodbc.connect(os.environ["TEST_SQL_CONNECTION_STRING"]),
            pool_size=4, max_overflow=0, pool_timeout=0.25,
        )
        with cls.engine.begin() as conn:
            for batch in Path(database.__file__).with_name("schema.sql").read_text().split("\nGO\n"):
                if batch.strip():
                    conn.exec_driver_sql(batch)
            database.seed_orders(conn, 100)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        for name in ("slow-query", "sql-blocking", "pool-exhaustion", "retry-storm"):
            (Path(self.directory.name) / name).write_text("false")
        env = patch.dict(os.environ, {"FAULTS_DIR": self.directory.name})
        env.start()
        self.addCleanup(env.stop)
        engine = patch.object(database, "engine", self.engine)
        engine.start()
        self.addCleanup(engine.stop)

    def flag(self, name):
        (Path(self.directory.name) / name).write_text("true")

    def test_report_statement_count_and_result_shape(self):
        baseline = database.report("Demo")
        self.flag("slow-query")
        slow = database.report("Demo")
        self.assertEqual(baseline["sql_statements"], 1)
        self.assertEqual(slow["sql_statements"], 51)
        self.assertEqual(len(slow["orders"]), 50)
        self.assertEqual(set(slow["orders"][0]), {"id", "product_id", "quantity", "total"})
        self.assertEqual(database.report("no-such-product")["orders"], [])

    def test_order_and_inventory_are_one_transaction(self):
        order = {"id": "atomic-order", "product_id": "sku-002", "quantity": 2, "total": 90}
        database.save_order(order, "Hoodie")
        with self.engine.connect() as conn:
            before = conn.execute(text("SELECT Reserved FROM dbo.Inventory WHERE ProductId='sku-002'")).scalar_one()
        with self.assertRaises(IntegrityError):
            database.save_order(order, "Hoodie")
        with self.engine.connect() as conn:
            after = conn.execute(text("SELECT Reserved FROM dbo.Inventory WHERE ProductId='sku-002'")).scalar_one()
        self.assertEqual(before, after)
        self.assertIn(order, database.recent_orders())

    def test_pool_wait_is_bounded_and_recovers(self):
        connections = [self.engine.connect() for _ in range(4)]
        started = time.monotonic()
        try:
            with self.assertRaises(TimeoutError):
                database.recent_orders()
            self.assertLess(time.monotonic() - started, 1)
        finally:
            for conn in connections:
                conn.close()
        self.assertIsInstance(database.recent_orders(), list)

    def test_seeding_is_repeatable_and_creates_requested_dataset(self):
        with self.engine.begin() as conn:
            database.seed_orders(conn, 20000)
            database.seed_orders(conn, 20000)
            actual = conn.execute(text("SELECT COUNT(*) FROM dbo.Orders WHERE Id LIKE 'seed-%'")).scalar_one()
        self.assertEqual(actual, 20000)

    def test_connection_hold_and_blocking_are_bounded(self):
        self.flag("pool-exhaustion")
        started = time.monotonic()
        database.recent_orders()
        self.assertGreaterEqual(time.monotonic() - started, 4.8)
        self.flag("sql-blocking")
        order = {"id": "blocked-order", "product_id": "sku-002", "quantity": 1, "total": 45}
        with ThreadPoolExecutor(max_workers=2) as executor:
            report = executor.submit(database.report, "Demo")
            # Observe the actual uncommitted lock instead of assuming thread scheduling.
            locked = False
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                with self.engine.connect() as conn:
                    locks = conn.execute(text("""
                        SELECT COUNT(*) FROM sys.dm_tran_locks
                        WHERE resource_database_id=DB_ID() AND request_mode='IX'
                          AND resource_associated_entity_id=OBJECT_ID('dbo.Inventory')
                    """)).scalar_one()
                if locks:
                    locked = True
                    break
                time.sleep(0.05)
            self.assertTrue(locked, "Report did not acquire the inventory lock")
            started = time.monotonic()
            database.save_order(order, "Hoodie")
            self.assertGreater(time.monotonic() - started, 2)
            self.assertEqual(report.result(timeout=10)["sql_statements"], 3)
        # The blocker rolls back; only checkout may modify inventory.
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("SELECT COUNT(*) FROM dbo.Orders WHERE Id='blocked-order'")).scalar_one(), 1)


if __name__ == "__main__":
    unittest.main()

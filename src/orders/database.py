"""SQL persistence and bounded, opt-in database incident workloads."""

import argparse
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import struct
import time
import uuid

from azure.identity import DefaultAzureCredential
from opentelemetry import trace
import pyodbc
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

logger = logging.getLogger("contoso")
tracer = trace.get_tracer("contoso.orders.sql")
SQL_COPT_SS_ACCESS_TOKEN = 1256
pyodbc.pooling = False
credential = DefaultAzureCredential()


def connect(query_timeout=8):
    token = credential.get_token("https://database.windows.net/.default").token.encode("utf-16-le")
    connection = pyodbc.connect(
        "Driver={ODBC Driver 18 for SQL Server};"
        f"Server=tcp:{os.environ['SQL_SERVER']},1433;"
        f"Database={os.environ['SQL_DATABASE']};"
        "Encrypt=yes;TrustServerCertificate=no;Connection Timeout=5;",
        attrs_before={SQL_COPT_SS_ACCESS_TOKEN: struct.pack(f"<I{len(token)}s", len(token), token)},
    )
    connection.timeout = query_timeout
    return connection


engine = create_engine(
    "mssql+pyodbc://", creator=connect, pool_size=4, max_overflow=0,
    pool_timeout=2, pool_recycle=1500, pool_pre_ping=True,
)


def fault(name):
    value = (Path(os.getenv("FAULTS_DIR", "/etc/orders-faults")) / name).read_text().strip()
    if value not in ("true", "false"):
        logger.error("Invalid orders fault configuration: %s", name)
        raise ValueError(f"{name} must be true or false")
    return value == "true"


@contextmanager
def operation(name):
    started = time.monotonic()
    with tracer.start_as_current_span(name) as span:
        span.set_attribute("db.system", "mssql")
        span.set_attribute("db.operation.name", name)
        try:
            yield
        finally:
            elapsed = round((time.monotonic() - started) * 1000, 1)
            span.set_attribute("db.duration_ms", elapsed)
            logger.info("sql_operation=%s duration_ms=%s", name, elapsed)


def record(row):
    return {
        "id": row["Id"], "product_id": row["ProductId"],
        "quantity": row["Quantity"], "total": float(row["Total"]),
    }


def save_order(order, product_name):
    with operation("orders.insert"), engine.begin() as conn:
        conn.execute(text("""
            UPDATE dbo.Inventory SET Reserved = Reserved + :quantity
            WHERE ProductId = :product_id
        """), order)
        conn.execute(text("""
            INSERT dbo.Orders (Id, ProductId, ProductName, Quantity, Total)
            VALUES (:id, :product_id, :product_name, :quantity, :total)
        """), {**order, "product_name": product_name})


def recent_orders():
    with operation("orders.recent"), engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT TOP (20) Id, ProductId, Quantity, Total
            FROM dbo.Orders ORDER BY CreatedAt DESC, Id DESC
        """)).mappings().all()
        if fault("pool-exhaustion"):
            logger.warning("fault=pool-exhaustion holding pooled connection for 5 seconds")
            conn.execute(text("WAITFOR DELAY '00:00:05'"))
        return [record(row) for row in rows]


def report(prefix):
    started = time.monotonic()
    slow = fault("slow-query")
    count = 1
    with operation("orders.report"), engine.connect() as conn:
        if fault("sql-blocking"):
            logger.warning("fault=sql-blocking holding Inventory lock for 6 seconds")
            conn.execute(text("""
                UPDATE dbo.Inventory SET Reserved = Reserved WHERE ProductId = 'sku-002';
                WAITFOR DELAY '00:00:06';
            """))
            count += 2
            # Connection close rolls back this deliberate lock holder.
        if slow:
            logger.warning("fault=slow-query non-sargable search and N+1 inventory lookups")
            rows = conn.execute(text("""
                SELECT TOP (50) Id, ProductId, Quantity, Total
                FROM dbo.Orders
                WHERE LOWER(ProductName) LIKE :pattern
                ORDER BY CHECKSUM(Id), CreatedAt DESC
            """), {"pattern": f"{prefix.lower()}%"}).mappings().all()
            for row in rows:
                conn.execute(text("""
                    SELECT Reserved FROM dbo.Inventory WHERE ProductId = :product_id
                """), {"product_id": row["ProductId"]}).all()
                count += 1
        else:
            rows = conn.execute(text("""
                SELECT TOP (50) Id, ProductId, Quantity, Total
                FROM dbo.Orders WHERE ProductName LIKE :pattern
                ORDER BY ProductName, CreatedAt DESC, Id DESC
            """), {"pattern": f"{prefix}%"}).mappings().all()
    elapsed = round((time.monotonic() - started) * 1000, 1)
    logger.info("report mode=%s sql_statements=%s duration_ms=%s", "scan-n-plus-one" if slow else "indexed", count, elapsed)
    return {"orders": [record(row) for row in rows], "query_mode": "scan-n-plus-one" if slow else "indexed",
            "sql_statements": count, "elapsed_ms": elapsed}


def initialize(client_id, seed_count):
    # Entra service principals/managed identities map to a SQL SID derived from the client (app) ID.
    sid = "0x" + uuid.UUID(client_id).bytes_le.hex()
    # Bootstrap (DDL + bulk seed) must not inherit the 8s runtime query timeout.
    engine = create_engine("mssql+pyodbc://", creator=lambda: connect(query_timeout=0), poolclass=NullPool)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("ALTER DATABASE CURRENT SET QUERY_STORE = ON")
        conn.exec_driver_sql("ALTER DATABASE CURRENT SET QUERY_STORE (OPERATION_MODE = READ_WRITE)")
    with engine.begin() as conn:
        for batch in Path(__file__).with_name("schema.sql").read_text().split("\nGO\n"):
            if batch.strip():
                conn.exec_driver_sql(batch)
        conn.exec_driver_sql(f"""
            IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = 'contoso-orders')
                CREATE USER [contoso-orders] WITH SID = {sid}, TYPE = E;
            GRANT SELECT, INSERT ON dbo.Orders TO [contoso-orders];
            GRANT SELECT, UPDATE ON dbo.Inventory TO [contoso-orders];
        """)
        if seed_count:
            seed_orders(conn, seed_count)


def seed_orders(conn, count):
    conn.execute(text("""
        WITH numbers AS (
            SELECT TOP (:count) ROW_NUMBER() OVER (ORDER BY a.object_id, b.object_id) AS n
            FROM sys.all_objects a CROSS JOIN sys.all_objects b
        )
        INSERT dbo.Orders (Id, ProductId, ProductName, Quantity, Total)
        SELECT CONCAT('seed-', n), 'sku-002', 'Demo Hoodie', 1, 45.00
        FROM numbers
        WHERE NOT EXISTS (SELECT 1 FROM dbo.Orders WHERE Id = CONCAT('seed-', n))
    """), {"count": count})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--seed", type=int, default=0, metavar="0..100000")
    args = parser.parse_args()
    if not 0 <= args.seed <= 100000:
        parser.error("--seed must be between 0 and 100000")
    initialize(args.client_id, args.seed)
    print("Schema, runtime user and requested demo data initialized.")

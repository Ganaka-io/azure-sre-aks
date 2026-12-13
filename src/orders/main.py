"""Orders service - SQL system of record with a best-effort Redis read cache."""

import json
import logging
import os
import uuid
import time

if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="contoso")

import redis
import requests
from azure.core.exceptions import AzureError
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from prometheus_client import CollectorRegistry
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import database

logger = logging.getLogger("contoso")
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO)

# Scenario "crashloop": removing this env var makes the container crash on startup.
REDIS_HOST = os.environ["REDIS_HOST"]
CATALOG_URL = os.getenv("CATALOG_URL", "http://catalog")

store = redis.Redis(host=REDIS_HOST, port=6379, socket_timeout=2, socket_connect_timeout=2, decode_responses=True)
app = FastAPI(title="orders")
Instrumentator(
    registry=CollectorRegistry(),
    excluded_handlers=["^/metrics$", "^/health$", "^/ready$"],
).instrument(
    app, latency_lowr_buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
).expose(app, include_in_schema=False)


class OrderRequest(BaseModel):
    product_id: str
    quantity: int = Field(gt=0, le=100)


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/ready")
def ready():
    try:
        with database.engine.connect() as conn:
            conn.execute(text("SELECT TOP (1) Id FROM dbo.Orders"))
    except (SQLAlchemyError, AzureError):
        logger.exception("SQL readiness check failed")
        raise HTTPException(status_code=503, detail="SQL unavailable or schema not initialized")
    return {"status": "ready"}


@app.post("/orders", status_code=201)
def create_order(order: OrderRequest):
    retry_storm = database.fault("retry-storm")
    attempts = 4 if retry_storm else 1
    for attempt in range(attempts):
        try:
            resp = requests.get(
                f"{CATALOG_URL}/products/{order.product_id}",
                timeout=0.25 if retry_storm else 10,
            )
            break
        except requests.RequestException:
            logger.exception("catalog_dependency attempt=%s max_attempts=%s", attempt + 1, attempts)
            if attempt + 1 == attempts:
                raise HTTPException(status_code=503, detail="Catalog unavailable")
            # Deliberately no jitter in the retry-storm scenario.
            time.sleep(0.05)
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Product not found")
    if not 200 <= resp.status_code < 300:
        logger.error("Catalog returned HTTP %s for product %s", resp.status_code, order.product_id)
        raise HTTPException(status_code=503, detail="Catalog unavailable")
    product = resp.json()
    price = product["price"]
    record = {
        "id": str(uuid.uuid4()),
        "product_id": order.product_id,
        "quantity": order.quantity,
        "total": round(price * order.quantity, 2),
    }
    try:
        database.save_order(record, product["name"])
    except (SQLAlchemyError, AzureError):
        logger.exception("Failed to commit order to SQL")
        raise HTTPException(status_code=503, detail="Order store unavailable")
    try:
        store.delete("orders:recent")
    except redis.RedisError:
        logger.exception("Order committed to SQL; Redis cache invalidation failed")
    logger.info("Order %s created for %s", record["id"], order.product_id)
    return record


@app.get("/orders")
def list_orders():
    try:
        if not database.fault("pool-exhaustion"):
            cached = store.get("orders:recent")
            if cached:
                return json.loads(cached)
    except redis.RedisError:
        logger.exception("Redis cache read failed; falling back to SQL")
    try:
        records = database.recent_orders()
    except (SQLAlchemyError, AzureError):
        logger.exception("Failed to read orders from SQL")
        raise HTTPException(status_code=503, detail="Order store unavailable")
    try:
        store.setex("orders:recent", 5, json.dumps(records))
    except redis.RedisError:
        logger.exception("Redis cache write failed; serving committed SQL records")
    return records


@app.get("/reports/orders")
def orders_report(prefix: str = Query(default="Demo", min_length=1, max_length=80)):
    try:
        return database.report(prefix)
    except (SQLAlchemyError, AzureError):
        logger.exception("SQL report failed")
        raise HTTPException(status_code=503, detail="SQL report unavailable")

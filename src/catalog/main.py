"""Catalog service - product data plus runtime faults driven by the catalog-faults ConfigMap."""

import logging
import os
import random
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="contoso")

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CollectorRegistry
from prometheus_fastapi_instrumentator import Instrumentator

logger = logging.getLogger("contoso")
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO)

FAULTS_DIR = Path(os.getenv("FAULTS_DIR", "/etc/faults"))

PRODUCTS = {
    "sku-001": {"id": "sku-001", "name": "Coffee Mug", "price": 12.50},
    "sku-002": {"id": "sku-002", "name": "Hoodie", "price": 45.00},
    "sku-003": {"id": "sku-003", "name": "Sticker Pack", "price": 5.99},
    "sku-004": {"id": "sku-004", "name": "Water Bottle", "price": 18.75},
}

_price_cache: list[bytes] = []


def fault(name: str, default: str = "") -> str:
    # ConfigMap volume updates reach the pod without a restart (kubelet sync ~1 min).
    try:
        return (FAULTS_DIR / name).read_text().strip()
    except OSError:
        return default


def flag(name: str) -> bool:
    return fault(name, "false").lower() in ("1", "true", "yes", "on")


def number(name: str) -> int:
    try:
        return int(fault(name, "0"))
    except ValueError:
        return 0


def _leak_memory() -> None:
    while True:
        if flag("memory-leak"):
            _price_cache.append(b"x" * (10 * 1024 * 1024))
        time.sleep(5)


def _burn_cpu() -> None:
    while True:
        if flag("cpu-spike"):
            end = time.time() + 1
            while time.time() < end:
                sum(i * i for i in range(10_000))
        else:
            time.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    threading.Thread(target=_leak_memory, daemon=True).start()
    threading.Thread(target=_burn_cpu, daemon=True).start()
    logger.info("Catalog service started")
    yield


app = FastAPI(title="catalog", lifespan=lifespan)
Instrumentator(
    registry=CollectorRegistry(),
    excluded_handlers=["^/metrics$", "^/health$", "^/ready$"],
).instrument(
    app, latency_lowr_buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
).expose(app, include_in_schema=False)


@app.middleware("http")
async def metrics_fault(request: Request, call_next):
    # Simulates a broken exporter: the app keeps serving traffic but Prometheus scrapes fail.
    if request.url.path == "/metrics" and flag("metrics-fail"):
        return PlainTextResponse("metrics exporter unavailable", status_code=503)
    return await call_next(request)


def _maybe_delay() -> None:
    delay = number("latency-ms")
    if delay > 0:
        time.sleep(delay / 1000)


def _maybe_fail() -> None:
    percent = min(max(number("error-percent"), 0), 100)
    if percent and random.randrange(100) < percent:
        logger.error("Catalog pricing backend returned an internal error")
        raise HTTPException(status_code=500, detail="Pricing backend error")


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/ready")
def ready():
    if flag("readiness-fail"):
        logger.error("Readiness check failed: price cache warm-up did not complete")
        return JSONResponse({"status": "not ready"}, status_code=503)
    return {"status": "ready"}


@app.get("/faults")
def faults():
    return {
        "latency-ms": number("latency-ms"),
        "memory-leak": flag("memory-leak"),
        "cpu-spike": flag("cpu-spike"),
        "readiness-fail": flag("readiness-fail"),
        "error-percent": number("error-percent"),
        "metrics-fail": flag("metrics-fail"),
    }


@app.get("/products")
def list_products():
    _maybe_delay()
    _maybe_fail()
    return list(PRODUCTS.values())


@app.get("/products/{product_id}")
def get_product(product_id: str):
    _maybe_delay()
    _maybe_fail()
    product = PRODUCTS.get(product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return product

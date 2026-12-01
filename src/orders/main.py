"""Orders service - creates orders, looks up prices in catalog, stores orders in Redis."""

import json
import logging
import os
import uuid

if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="contoso")

import redis
import requests
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger("contoso")
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO)

# Scenario "crashloop": removing this env var makes the container crash on startup.
REDIS_HOST = os.environ["REDIS_HOST"]
CATALOG_URL = os.getenv("CATALOG_URL", "http://catalog")

store = redis.Redis(host=REDIS_HOST, port=6379, socket_timeout=2, decode_responses=True)
app = FastAPI(title="orders")


class OrderRequest(BaseModel):
    product_id: str
    quantity: int = Field(gt=0, le=100)


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/ready")
def ready():
    return {"status": "ready"}


@app.post("/orders", status_code=201)
def create_order(order: OrderRequest):
    resp = requests.get(f"{CATALOG_URL}/products/{order.product_id}", timeout=10)
    # Intentional latent bug for the "code-bug" scenario: a 404 from catalog isn't handled, so unknown products raise KeyError.
    price = resp.json()["price"]
    record = {
        "id": str(uuid.uuid4()),
        "product_id": order.product_id,
        "quantity": order.quantity,
        "total": round(price * order.quantity, 2),
    }
    try:
        store.lpush("orders", json.dumps(record))
        store.ltrim("orders", 0, 99)
    except redis.RedisError:
        logger.exception("Failed to save order to Redis at %s", REDIS_HOST)
        raise HTTPException(status_code=503, detail="Order store unavailable")
    logger.info("Order %s created for %s", record["id"], order.product_id)
    return record


@app.get("/orders")
def list_orders():
    try:
        return [json.loads(item) for item in store.lrange("orders", 0, 19)]
    except redis.RedisError:
        logger.exception("Failed to read orders from Redis at %s", REDIS_HOST)
        raise HTTPException(status_code=503, detail="Order store unavailable")

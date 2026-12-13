"""Frontend service - web page and API gateway in front of catalog and orders."""

import logging
import os

if os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING"):
    from azure.monitor.opentelemetry import configure_azure_monitor

    configure_azure_monitor(logger_name="contoso")

import requests
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from prometheus_client import CollectorRegistry
from prometheus_fastapi_instrumentator import Instrumentator

logger = logging.getLogger("contoso")
logger.setLevel(logging.INFO)
logging.basicConfig(level=logging.INFO)

CATALOG_URL = os.getenv("CATALOG_URL", "http://catalog")
ORDERS_URL = os.getenv("ORDERS_URL", "http://orders")

app = FastAPI(title="frontend")
Instrumentator(
    registry=CollectorRegistry(),
    excluded_handlers=["^/metrics$", "^/health$", "^/ready$"],
).instrument(
    app, latency_lowr_buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
).expose(app, include_in_schema=False)


def _call(method: str, url: str, **kwargs) -> JSONResponse:
    try:
        resp = requests.request(method, url, timeout=10, **kwargs)
    except requests.RequestException:
        logger.exception("Call to %s failed", url)
        raise HTTPException(status_code=502, detail="Upstream service unavailable")
    if resp.status_code >= 500:
        logger.error("Upstream %s returned HTTP %s", url, resp.status_code)
        raise HTTPException(status_code=502, detail="Upstream service error")
    return JSONResponse(resp.json(), status_code=resp.status_code)


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/api/products")
def products():
    return _call("GET", f"{CATALOG_URL}/products")


@app.get("/api/products/{product_id}")
def product(product_id: str):
    return _call("GET", f"{CATALOG_URL}/products/{product_id}")


@app.get("/api/orders")
def orders():
    return _call("GET", f"{ORDERS_URL}/orders")


@app.post("/api/orders")
def create_order(order: dict = Body(...)):
    return _call("POST", f"{ORDERS_URL}/orders", json=order)


@app.get("/api/reports/orders")
def orders_report(prefix: str = Query(default="Demo", min_length=1, max_length=80)):
    return _call("GET", f"{ORDERS_URL}/reports/orders", params={"prefix": prefix})


@app.get("/", response_class=HTMLResponse)
def index():
    return """<!doctype html>
<html><head><title>Contoso Orders</title></head>
<body style="font-family:sans-serif;max-width:720px;margin:40px auto">
<h1>Contoso Orders</h1>
<p>frontend &rarr; catalog / orders &rarr; Azure SQL + Redis cache, running on AKS.</p>
<p><button onclick="loadReport()">Run order report</button> <span id="report"></span></p>
<h2>Products</h2><ul id="products"></ul>
<h2>Recent orders</h2><ul id="orders"></ul>
<p id="status"></p>
<script>
async function loadReport() {
  const status = document.getElementById("report");
  status.textContent = "Running...";
  try {
    const response = await fetch("/api/reports/orders");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const report = await response.json();
    status.textContent = `${report.query_mode}: ${report.sql_statements} SQL statements, ${report.elapsed_ms} ms`;
  } catch (e) { status.textContent = `Report failed: ${e.message}`; }
}
async function load() {
  const status = document.getElementById("status");
  try {
    const products = await (await fetch("/api/products")).json();
    const list = document.getElementById("products");
    list.replaceChildren();
    for (const p of products) {
      const li = document.createElement("li");
      li.textContent = `${p.name} - $${p.price} `;
      const btn = document.createElement("button");
      btn.textContent = "Order";
      btn.onclick = async () => {
        const r = await fetch("/api/orders", {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({product_id: p.id, quantity: 1})});
        status.textContent = r.ok ? "Order placed" : `Order failed (HTTP ${r.status})`;
        loadOrders();
      };
      li.appendChild(btn);
      list.appendChild(li);
    }
  } catch (e) { status.textContent = "Could not load products"; }
  loadOrders();
}
async function loadOrders() {
  const list = document.getElementById("orders");
  list.replaceChildren();
  try {
    for (const o of await (await fetch("/api/orders")).json()) {
      const li = document.createElement("li");
      li.textContent = `${o.product_id} x${o.quantity} = $${o.total}`;
      list.appendChild(li);
    }
  } catch (e) { list.textContent = "Could not load orders"; }
}
load();
</script></body></html>"""

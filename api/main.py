"""FastAPI backend and dashboard.

Rules for this file:
- Reads come only from views (v_zone_status, v_latest_telemetry, v_alerts, ...).
- Writes go through the database's own entry points: acknowledge_alert(),
  resolve_alert() and wildfire.ingest (one reading insert per request).
- No risk or alert logic here. Errors raised by the database are passed on
  with their message: WF409/WF410 -> 409, WF404 -> 404, rejected reading -> 422.
- Live updates: GET /events holds a LISTEN wildfire_changes connection open and
  forwards every NOTIFY (sent by the change_log triggers) to the browser as a
  Server-Sent Event, so any committed change is on the dashboard at once.

Run it with  .\\run.ps1 api  (binds 127.0.0.1:8000 only).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, field_validator, model_validator

from wildfire import db
from wildfire.ingest import insert_reading

HERE = Path(__file__).resolve().parent
db.load_env()

app = FastAPI(
    title="Wildfire Early-Warning API",
    description="Thin layer over PostgreSQL views and functions. The database holds the rules.",
    version="1.0",
)
app.state.dbname = None          # None -> WILDFIRE_DB; tests point this at the test database
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")

API_APP_NAME = "wildfire-api"            # application_name: change_log shows changes made via the API as this
CHANGE_CHANNEL = "wildfire_changes"      # NOTIFY channel used by the log_change() triggers (005_change_feed.sql)
KEEPALIVE_SECONDS = 15


# ------------------------------------------------------------------ database
class DatabaseUnavailable(Exception):
    pass


def unavailable_message() -> str:
    host, port = os.getenv("PGHOST", "localhost"), os.getenv("PGPORT", "5432")
    return (f"Database unavailable at {host}:{port}. "
            r"Start it with .\run.ps1 pg-start (then reload this page).")


def get_conn(request: Request):
    try:
        conn = psycopg.connect(db.conninfo(request.app.state.dbname, API_APP_NAME), autocommit=True,
                               connect_timeout=3, row_factory=dict_row)
    except psycopg.OperationalError as exc:
        raise DatabaseUnavailable(str(exc)) from exc
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(DatabaseUnavailable)
@app.exception_handler(psycopg.OperationalError)
async def database_unavailable(request: Request, exc: Exception):
    return JSONResponse(status_code=503, content={"detail": unavailable_message()})


def db_error(exc: psycopg.Error) -> HTTPException:
    """Map database errors to HTTP with the database's own message."""
    message = exc.diag.message_primary or str(exc)
    if exc.sqlstate in ("WF409", "WF410"):
        return HTTPException(status_code=409, detail=message)
    if exc.sqlstate == "WF404":
        return HTTPException(status_code=404, detail=message)
    return HTTPException(status_code=400, detail=message)


def rows(conn, query: str, params=None) -> list[dict]:
    return jsonable_encoder(conn.execute(query, params).fetchall())


# -------------------------------------------------------------------- models
class AcknowledgeIn(BaseModel):
    name: str = Field(..., description="Who is acknowledging (required, not blank)")

    @field_validator("name")
    @classmethod
    def not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be empty")
        if len(value) > 100:
            raise ValueError("name must be at most 100 characters")
        return value


class ReadingIn(BaseModel):
    node_code: str | None = Field(None, examples=["N-01"])
    node_id: int | None = None
    recorded_at: datetime | None = Field(None, description="Defaults to the server's current time")
    temperature_c: float
    humidity_pct: float
    wind_kmh: float
    smoke_ppm: float

    @model_validator(mode="after")
    def one_node_reference(self):
        if (self.node_code is None) == (self.node_id is None):
            raise ValueError("give exactly one of node_code or node_id")
        return self


# ---------------------------------------------------------------- dashboard
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def dashboard(request: Request):
    # The page itself needs no database: its JavaScript polls the JSON endpoints
    # and shows the 503 message if the database is down.
    # ?v=<mtime> makes the browser fetch changed CSS/JS instead of a stale cached copy.
    version = int(max(f.stat().st_mtime for f in (HERE / "static").iterdir()))
    return templates.TemplateResponse(request, "dashboard.html", {"refresh_seconds": 5, "asset_version": version})


@app.get("/health")
def health(conn=Depends(get_conn)):
    """Which PostgreSQL server and database the API is connected to (shown in the dashboard header)."""
    version = conn.execute("SHOW server_version").fetchone()["server_version"]
    info = conn.info
    return {"database": "ok", "postgres": version, "dbname": info.dbname,
            "host": info.host, "port": info.port, "live_channel": CHANGE_CHANNEL}


# ---------------------------------------------------------------- read API
@app.get("/zones/risk")
def zones_risk(conn=Depends(get_conn)):
    """Every zone: risk score and band (trend) plus its unresolved alert, if any (instant)."""
    return rows(conn, "SELECT * FROM v_zone_status ORDER BY zone_id")


@app.get("/nodes/latest")
def nodes_latest(conn=Depends(get_conn)):
    return rows(conn, "SELECT * FROM v_latest_telemetry ORDER BY node_code")


@app.get("/nodes/attention")
def nodes_attention(conn=Depends(get_conn)):
    """Silent active nodes and nodes in maintenance/offline."""
    return rows(conn, "SELECT * FROM v_node_attention ORDER BY is_silent DESC, node_code")


@app.get("/alerts")
def alerts(status: Literal["active", "open", "acknowledged", "resolved", "all"] = "active",
           conn=Depends(get_conn)):
    """active = open or acknowledged (default)."""
    if status == "active":
        return rows(conn, "SELECT * FROM v_active_alerts")
    if status == "all":
        return rows(conn, "SELECT * FROM v_alerts ORDER BY alert_id DESC")
    return rows(conn, "SELECT * FROM v_alerts WHERE status = %s::alert_status ORDER BY alert_id DESC",
                (status,))


@app.get("/zones/{zone_id}/readings")
def zone_readings(zone_id: int, minutes: int = Query(30, ge=1, le=7 * 24 * 60), conn=Depends(get_conn)):
    zone = conn.execute("SELECT zone_name FROM v_zone_risk WHERE zone_id = %s", (zone_id,)).fetchone()
    if zone is None:
        raise HTTPException(status_code=404, detail=f"Zone {zone_id} does not exist")
    readings = rows(conn, """
        SELECT * FROM v_reading_detail
        WHERE zone_id = %s AND recorded_at >= now() - make_interval(mins => %s)
        ORDER BY recorded_at DESC""", (zone_id, minutes))
    return {"zone_id": zone_id, "zone_name": zone["zone_name"], "minutes": minutes,
            "count": len(readings), "readings": readings}


@app.get("/rejections")
def rejections(minutes: int = Query(60, ge=1, le=7 * 24 * 60), limit: int = Query(20, ge=1, le=500),
               conn=Depends(get_conn)):
    """Rejected readings in the last `minutes`: total count plus the newest `limit` messages."""
    where = "WHERE rejected_at >= now() - make_interval(mins => %s)"
    count = conn.execute(f"SELECT count(*) AS n FROM v_rejected_reading {where}", (minutes,)).fetchone()["n"]
    items = rows(conn, f"SELECT * FROM v_rejected_reading {where} ORDER BY rejection_id DESC LIMIT %s",
                 (minutes, limit))
    return {"minutes": minutes, "count": count, "items": items}


@app.get("/changes")
def changes(limit: int = Query(25, ge=1, le=500), after_id: int = Query(0, ge=0), conn=Depends(get_conn)):
    """Newest rows of the change_log audit trail: every inserted, updated or deleted row."""
    return rows(conn, "SELECT * FROM v_change_feed WHERE change_id > %s ORDER BY change_id DESC LIMIT %s",
                (after_id, limit))


# -------------------------------------------------------------- live push
def sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


def change_stream(listen_conn: psycopg.Connection, keepalive: float = KEEPALIVE_SECONDS):
    """Yield Server-Sent Events: one 'change' event per NOTIFY on wildfire_changes.

    `listen_conn` must already be LISTENing. A comment line is sent every `keepalive`
    seconds so proxies keep the connection open and a closed browser tab is noticed.
    The connection is closed when the generator is closed (tab closed, server stopped).
    """
    try:
        yield "retry: 3000\n\n" + sse("ready", json.dumps({"channel": CHANGE_CHANNEL}))
        while True:
            for notify in listen_conn.notifies(timeout=keepalive):
                yield sse("change", notify.payload)
            yield ": keep-alive\n\n"
    finally:
        listen_conn.close()


@app.get("/events")
def events(request: Request):
    """Server-Sent Events stream of database changes (PostgreSQL LISTEN/NOTIFY -> browser)."""
    try:
        listen_conn = psycopg.connect(db.conninfo(request.app.state.dbname, API_APP_NAME + "-listen"),
                                      autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        raise DatabaseUnavailable(str(exc)) from exc
    listen_conn.execute(f"LISTEN {CHANGE_CHANNEL}")
    return StreamingResponse(change_stream(listen_conn), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --------------------------------------------------------------- write API
@app.post("/alerts/{alert_id}/acknowledge")
def acknowledge(alert_id: int, body: AcknowledgeIn, conn=Depends(get_conn)):
    try:
        conn.execute("SELECT acknowledge_alert(%s, %s)", (alert_id, body.name))
    except psycopg.Error as exc:
        if isinstance(exc, psycopg.OperationalError):
            raise
        raise db_error(exc) from exc
    return rows(conn, "SELECT * FROM v_alerts WHERE alert_id = %s", (alert_id,))[0]


@app.post("/alerts/{alert_id}/resolve")
def resolve(alert_id: int, conn=Depends(get_conn)):
    try:
        conn.execute("SELECT resolve_alert(%s)", (alert_id,))
    except psycopg.Error as exc:
        if isinstance(exc, psycopg.OperationalError):
            raise
        raise db_error(exc) from exc
    return rows(conn, "SELECT * FROM v_alerts WHERE alert_id = %s", (alert_id,))[0]


@app.post("/readings", status_code=201)
def post_reading(body: ReadingIn, conn=Depends(get_conn)):
    """Manual injection for the demo. The database validates; rejections are logged and returned as 422."""
    if body.node_code is not None:
        node = conn.execute("SELECT node_id, node_code FROM v_latest_telemetry WHERE node_code = %s",
                            (body.node_code,)).fetchone()
        if node is None:
            raise HTTPException(status_code=404, detail=f"Unknown node code {body.node_code}")
        node_id, label = node["node_id"], node["node_code"]
    else:
        node = conn.execute("SELECT node_code FROM v_latest_telemetry WHERE node_id = %s",
                            (body.node_id,)).fetchone()
        node_id, label = body.node_id, (node["node_code"] if node else None)

    result = insert_reading(
        conn, node_id, body.recorded_at or datetime.now(timezone.utc),
        body.temperature_c, body.humidity_pct, body.wind_kmh, body.smoke_ppm,
        node_label=label, source="api",
    )
    if not result.ok:
        return JSONResponse(status_code=422, content={
            "detail": result.error, "sqlstate": result.sqlstate, "logged_to": "rejected_reading"})
    return {
        "reading_id": result.reading_id,
        "alert": None if result.alert_event is None else {
            "alert_id": result.alert_id, "event": result.alert_event,
            "severity": result.alert_severity, "previous_severity": result.previous_severity,
        },
    }

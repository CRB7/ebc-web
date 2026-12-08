"""Serveur web EBC-A20 (FastAPI)."""
from __future__ import annotations

import asyncio
import csv
import io
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .db import DB
from .device import SerialDevice, SimDevice
from .engine import LIMITS, PRESETS, STEP_TYPES, Engine, StepError, validate_steps

PORT = os.environ.get("EBC_PORT", "/dev/ttyUSB0")
DB_PATH = os.environ.get("EBC_DB", "/data/ebc.db")
SIM_SPEED = float(os.environ.get("EBC_SIM_SPEED", "20"))
STATIC = Path(__file__).parent / "static"

db = DB(DB_PATH)
db.mark_interrupted()
db.seed_programs(PRESETS)

clients: set[asyncio.Queue] = set()
loop: asyncio.AbstractEventLoop | None = None


def publish(ev: dict) -> None:
    if loop is None:
        return
    def push():
        for q in list(clients):
            if q.qsize() < 500:
                q.put_nowait(ev)
    loop.call_soon_threadsafe(push)


def device_factory():
    if PORT == "sim":
        return SimDevice(speed=SIM_SPEED)
    return SerialDevice(PORT)


engine = Engine(device_factory, db, publish)


@asynccontextmanager
async def lifespan(_app):
    global loop
    loop = asyncio.get_running_loop()
    engine.start()
    yield


app = FastAPI(title="EBC-A20 Web", lifespan=lifespan)


# ------------------------------------------------------------------ modèles
class ProgramIn(BaseModel):
    name: str
    steps: list[dict]


class RunIn(BaseModel):
    name: str = ""
    battery: str = ""
    notes: str = ""
    program_id: int | None = None
    steps: list[dict] | None = None


class TestPatch(BaseModel):
    name: str
    battery: str
    notes: str = ""


class TestIds(BaseModel):
    ids: list[int]


def _err(e: Exception):
    raise HTTPException(400, str(e))


# ------------------------------------------------------------------ état
@app.get("/api/status")
def status():
    return engine.status()


@app.get("/api/meta")
def meta():
    return {"step_types": STEP_TYPES, "limits": LIMITS, "port": PORT,
            "simulator": PORT == "sim"}


@app.get("/api/log")
def log():
    return list(engine.log)


@app.post("/api/run")
def run(body: RunIn):
    steps, pname = body.steps, "Personnalisé"
    if body.program_id:
        prog = db.get_program(body.program_id)
        if not prog:
            raise HTTPException(404, "programme introuvable")
        steps, pname = prog["steps"], prog["name"]
    if not steps:
        raise HTTPException(400, "aucune étape")
    name = body.name or pname
    try:
        tid = engine.submit("start", steps=steps, name=name, battery=body.battery.strip(),
                            notes=body.notes, program_name=pname)
    except StepError as e:
        _err(e)
    return {"test_id": tid}


@app.post("/api/stop")
def stop():
    engine.submit("stop")
    return {"ok": True}


@app.post("/api/skip")
def skip():
    engine.submit("skip")
    return {"ok": True}


@app.post("/api/reconnect")
def reconnect():
    engine.submit("reconnect")
    return {"ok": True}


# ------------------------------------------------------------------ programmes
@app.get("/api/programs")
def programs():
    return db.list_programs()


@app.post("/api/programs")
def create_program(body: ProgramIn):
    try:
        steps = validate_steps(body.steps)
    except StepError as e:
        _err(e)
    return {"id": db.save_program(body.name.strip() or "Sans nom", steps)}


@app.put("/api/programs/{pid}")
def update_program(pid: int, body: ProgramIn):
    try:
        steps = validate_steps(body.steps)
    except StepError as e:
        _err(e)
    db.save_program(body.name.strip() or "Sans nom", steps, pid)
    return {"id": pid}


@app.delete("/api/programs/{pid}")
def delete_program(pid: int):
    db.delete_program(pid)
    return {"ok": True}


# ------------------------------------------------------------------ historique
@app.get("/api/tests")
def tests():
    return db.list_tests()


@app.get("/api/tests/{tid}")
def test(tid: int):
    t = db.get_test(tid)
    if not t:
        raise HTTPException(404)
    return t


@app.patch("/api/tests/{tid}")
def patch_test(tid: int, body: TestPatch):
    db.update_test(tid, body.name, body.battery.strip(), body.notes)
    return {"ok": True}


@app.delete("/api/tests/{tid}")
def delete_test(tid: int):
    if engine.run_ and engine.run_.test_id == tid:
        raise HTTPException(400, "test en cours")
    db.delete_test(tid)
    return {"ok": True}


@app.post("/api/tests/delete")
def delete_tests(body: TestIds):
    """Suppression groupée ; le test en cours est ignoré."""
    running = engine.run_.test_id if engine.run_ else None
    ids = [i for i in body.ids if i != running]
    n = db.delete_tests(ids)
    return {"deleted": n, "skipped_running": running in body.ids}


def _csv_response(rows: list[list], filename: str) -> StreamingResponse:
    """CSV `;` en UTF-8 avec BOM : Excel l'ouvre avec les accents corrects."""
    buf = io.StringIO()
    buf.write("﻿")
    csv.writer(buf, delimiter=";").writerows(rows)
    return StreamingResponse(
        iter([buf.getvalue().encode("utf-8")]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/tests/{tid}/samples")
def test_samples(tid: int, max: int = 3000):
    return db.samples(tid, max)


@app.get("/api/tests/{tid}/csv")
def test_csv(tid: int):
    t = db.get_test(tid)
    if not t:
        raise HTTPException(404)
    rows = [["temps_s", "etape", "type", "tension_V", "courant_A", "capacite_etape_Ah",
             "energie_etape_Wh", "mode"]]
    types = {s["step"]: s["type"] for s in t["steps"]}
    steps = t["program"].get("steps", [])
    for r in db.samples(tid):
        typ = types.get(r["step"]) or (steps[r["step"]]["type"] if r["step"] < len(steps) else "")
        rows.append([r["t"], r["step"] + 1, typ, f"{r['v']:.3f}", f"{r['i']:.2f}",
                     f"{r['cap']:.4f}", f"{r['wh']:.4f}", r["mode"]])
    # nom de fichier ASCII : un en-tête HTTP n'accepte pas n'importe quel caractère
    safe = "".join(c if c.isascii() and c.isalnum() else "_"
                   for c in (t["battery"] or t["name"] or "test"))
    return _csv_response(rows, f"test{tid}_{safe}.csv")


# ------------------------------------------------------------------ comparaison
@app.get("/api/batteries")
def batteries():
    return _batteries()


def _batteries():
    """Une ligne par étiquette de batterie : dernier test complet."""
    out: dict[str, dict] = {}
    for t in db.list_tests():
        label = t["battery"] or "(sans nom)"
        s = t["summary"] or {}
        if not s.get("capacity_ah"):
            continue
        b = out.setdefault(label, {"battery": label, "tests": 0, "best_ah": 0})
        b["tests"] += 1
        b["best_ah"] = max(b["best_ah"], s["capacity_ah"])
        if "last" not in b:  # list_tests est trié du plus récent au plus ancien
            b["last"] = {"test_id": t["id"], "date": t["started"], **s}
    return sorted(out.values(), key=lambda b: -(b["last"]["capacity_ah"]))


def _fmt_date(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M") if ts else ""


def _num(v, d: int) -> str:
    return "" if v is None else f"{v:.{d}f}"


@app.get("/api/batteries/csv")
def batteries_csv():
    """Export du classement (même contenu que le tableau de l'onglet Comparaison)."""
    rows = [["rang", "batterie", "capacite_mAh", "energie_Wh", "r_interne_mOhm", "v_moy_V",
             "meilleure_mAh", "nb_tests", "date_dernier_test", "test_id"]]
    for k, b in enumerate(_batteries(), 1):
        last = b["last"]
        rows.append([k, b["battery"], round(last["capacity_ah"] * 1000),
                     _num(last.get("energy_wh"), 3), _num(last.get("ir_mohm"), 0),
                     _num(last.get("v_avg"), 3), round(b["best_ah"] * 1000), b["tests"],
                     _fmt_date(last.get("date")), last["test_id"]])
    return _csv_response(rows, f"classement_{datetime.now():%Y%m%d}.csv")


def _parse_ids(ids: str) -> list[int]:
    return [int(x) for x in ids.split(",") if x.strip().isdigit()][:8]


def _discharge_curve(t: dict, step_div: int | None = 400) -> list[list[float]]:
    """Points (Ah, V) de la dernière décharge du test ; step_div=None : tous les points."""
    dis = [s for s in t["steps"] if s["type"].startswith("discharge") and s["capacity_ah"] > 0]
    if not dis:
        return []
    ref = dis[-1]["step"]
    pts = [r for r in db.samples(t["id"]) if r["step"] == ref and r["i"] > 0]
    k = max(1, len(pts) // step_div) if step_div else 1
    return [[round(r["cap"], 4), r["v"]] for r in pts[::k]]


@app.get("/api/compare")
def compare(ids: str):
    res = []
    for tid in _parse_ids(ids):
        t = db.get_test(tid)
        if not t:
            continue
        res.append({"id": tid, "name": t["name"], "battery": t["battery"],
                    "started": t["started"], "summary": t["summary"],
                    "curve": _discharge_curve(t)})
    return res


@app.get("/api/compare/csv")
def compare_csv(ids: str):
    """Courbes de décharge des tests cochés, format long (une ligne par mesure)."""
    rows = [["test_id", "batterie", "test", "date", "capacite_mAh", "tension_V"]]
    for tid in _parse_ids(ids):
        t = db.get_test(tid)
        if not t:
            continue
        for ah, v in _discharge_curve(t, step_div=None):
            rows.append([tid, t["battery"], t["name"], _fmt_date(t["started"]),
                         _num(ah * 1000, 1), _num(v, 3)])
    return _csv_response(rows, f"courbes_decharge_{datetime.now():%Y%m%d}.csv")


# ------------------------------------------------------------------ temps réel
@app.websocket("/ws")
async def ws(sock: WebSocket):
    await sock.accept()
    q: asyncio.Queue = asyncio.Queue()
    clients.add(q)
    try:
        await sock.send_json({"type": "status", "status": engine.status()})
        while True:
            ev = await q.get()
            await sock.send_json(ev)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        clients.discard(q)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")

"""Suppression de tests, suppression des prédéfinis, exports CSV de la comparaison."""
import importlib
import json
import time

import pytest

from app.db import DB


def _fake_test(db: DB, battery: str, cap_ah: float, n_points: int = 5) -> int:
    tid = db.create_test("t", battery, "", {"steps": []})
    for k in range(n_points):
        db.add_sample(tid, k, 0, 4.0 - 0.1 * k, 1.0, cap_ah * k / (n_points - 1), 0.0, 1)
    db.add_step_result(tid, 0, "discharge_cc", {"current": 1, "cutoff_v": 2.8}, {
        "t_start": 0, "t_end": n_points, "capacity_ah": cap_ah, "energy_wh": cap_ah * 3.7,
        "v_start": 4.0, "v_end": 3.6, "v_avg": 3.7, "ir_mohm": 50, "end_reason": "tension"})
    db.finish_test(tid, "done", {"capacity_ah": cap_ah, "energy_wh": cap_ah * 3.7,
                                 "v_avg": 3.7, "ir_mohm": 50})
    return tid


# ------------------------------------------------------------------ base de données
def test_delete_tests_removes_samples(tmp_path):
    db = DB(tmp_path / "t.db")
    a, b, c = (_fake_test(db, f"B{k}", 2.0) for k in range(3))
    assert db.delete_tests([a, c, a, 999]) == 2
    assert [t["id"] for t in db.list_tests()] == [b]
    assert db.samples(a) == [] and db.get_test(a) is None
    assert len(db.samples(b)) == 5
    assert db.delete_tests([]) == 0


def test_deleted_presets_are_not_recreated(tmp_path):
    presets = [("P1", [{"type": "rest", "minutes": 1}]), ("P2", [{"type": "rest", "minutes": 2}])]
    db = DB(tmp_path / "t.db")
    db.seed_programs(presets)
    assert sorted(p["name"] for p in db.list_programs()) == ["P1", "P2"]
    for p in db.list_programs():
        assert p["builtin"] == 1
        db.delete_program(p["id"])
    assert db.list_programs() == []
    db.c.close()
    db2 = DB(tmp_path / "t.db")          # redémarrage
    db2.seed_programs(presets)
    assert db2.list_programs() == []


def test_old_database_is_not_reseeded(tmp_path):
    """Base créée avant le drapeau : un seul prédéfini restant → on ne recrée pas les autres."""
    db = DB(tmp_path / "t.db")
    db.save_program("P1", [{"type": "rest", "minutes": 1}], builtin=True)
    db.seed_programs([("P1", []), ("P2", [])])
    assert [p["name"] for p in db.list_programs()] == ["P1"]


# ------------------------------------------------------------------ API
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EBC_PORT", "sim")
    monkeypatch.setenv("EBC_DB", str(tmp_path / "api.db"))
    from fastapi.testclient import TestClient
    import app.main as main
    main = importlib.reload(main)
    with TestClient(main.app) as c:
        c.main = main
        yield c
    main.loop = None   # le thread moteur (daemon) continue : on coupe sa diffusion


def test_api_bulk_delete(client):
    db = client.main.db
    ids = [_fake_test(db, f"B{k}", 1.0 + k) for k in range(3)]
    r = client.post("/api/tests/delete", json={"ids": ids[:2]})
    assert r.status_code == 200 and r.json() == {"deleted": 2, "skipped_running": False}
    assert [t["id"] for t in client.get("/api/tests").json()] == [ids[2]]


def test_api_delete_builtin_program(client):
    progs = client.get("/api/programs").json()
    builtin = [p for p in progs if p["builtin"]]
    assert builtin
    assert client.delete(f"/api/programs/{builtin[0]['id']}").status_code == 200
    left = [p["id"] for p in client.get("/api/programs").json()]
    assert builtin[0]["id"] not in left


def test_api_compare_csv(client):
    db = client.main.db
    a = _fake_test(db, "18650-A01", 2.5)
    b = _fake_test(db, "18650-A02", 2.9)

    r = client.get("/api/batteries/csv")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.content.startswith(b"\xef\xbb\xbf")      # BOM UTF-8 pour Excel
    lines = r.text.lstrip("﻿").strip().splitlines()
    assert lines[0].startswith("rang;batterie;capacite_mAh")
    assert lines[1].split(";")[:3] == ["1", "18650-A02", "2900"]
    assert lines[2].split(";")[:3] == ["2", "18650-A01", "2500"]

    r = client.get(f"/api/compare/csv?ids={a},{b}")
    assert r.status_code == 200
    lines = r.text.lstrip("﻿").strip().splitlines()
    assert lines[0] == "test_id;batterie;test;date;capacite_mAh;tension_V"
    assert len(lines) == 1 + 2 * 5    # toutes les mesures, sans sous-échantillonnage
    assert lines[-1].split(";")[0] == str(b) and lines[-1].endswith(";2900.0;3.600")

"""pytest 公共夹具：每个用例一个临时 SQLite 库，重载 app 模块以读取 MAILROOM_DB。"""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "mailroom-test.db"
    monkeypatch.setenv("MAILROOM_DB", str(db_file))
    import app.database as database
    import app.main as main

    importlib.reload(database)
    importlib.reload(main)
    database.init_db()
    with TestClient(main.app) as c:
        yield c


def register_dept(client, code: str, door: str, name: str | None = None) -> dict:
    r = client.post(
        "/api/departments",
        json={"code": code, "name": name or f"部门-{code}", "door": door},
    )
    assert r.status_code == 201, r.text
    return r.json()


def open_delivery(client, bag_no: str, dept_code: str) -> dict:
    r = client.post("/api/deliveries", json={"bag_no": bag_no, "dept_code": dept_code})
    assert r.status_code == 201, r.text
    return r.json()


def sign_slip(client, tracking_no: str, door: str):
    return client.post(
        "/api/deliveries/sign",
        json={"tracking_no": tracking_no, "actual_door": door},
    )


def preview_change(client, changes: list[dict], mode: str = "hold"):
    return client.post(
        "/api/departments/door-changes/preview",
        json={"changes": changes, "mode": mode},
    )


def submit_hold(client, changes: list[dict]):
    return client.post(
        "/api/departments/door-changes",
        json={"changes": changes, "mode": "hold"},
    )


def doors_snapshot(client) -> dict[str, str]:
    r = client.get("/api/departments")
    assert r.status_code == 200, r.text
    return {d["code"]: d["door"] for d in r.json()}

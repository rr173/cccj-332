"""污染事件登记与影响清单的规则测试。

影响范围只按分株谱系推导：源株 + 源株的后代；兄弟株、同温室其他植株不纳入。
"""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


# ---------------------------------------------------------------- 工具

def mk_greenhouse(c, name):
    r = c.post("/greenhouses", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_mother(c, code, group, k, gh):
    r = c.post("/mothers", json={
        "code": code, "source_group": group, "min_backups": k, "greenhouse_id": gh,
    })
    assert r.status_code == 201, r.text
    return r.json()


def mk_batch(c, code, parent, children):
    r = c.post("/batches", json={
        "code": code, "parent_plant_id": parent, "children": children,
    })
    assert r.status_code == 201, r.text
    return r.json()


def child_id(batch, code):
    for p in batch["plants"]:
        if p["code"] == code:
            return p["id"]
    raise KeyError(code)


def mk_event(c, sources, code=None, note=None):
    body = {"source_plant_ids": sources}
    if code is not None:
        body["code"] = code
    if note is not None:
        body["note"] = note
    r = c.post("/contaminations", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def set_disposition(c, event_id, plant_id, status, reason=None):
    return c.post(f"/contaminations/{event_id}/dispositions",
                  json={"plant_id": plant_id, "status": status, "reason": reason})


@pytest.fixture()
def garden(client):
    """谱系：

        M0 母株本体
        ├─ B1: A1(G1), A2(G2)          # A1、A2 是兄弟株
        │   ├─ B2(parent A1): D1(G1), D2(G2)
        │   │   └─ B3(parent D1): E1(G3)
        │   └─ B5(parent A2): S1(G2)   # 兄弟线的后代
        └─ B4: F1(G1)                  # 独立第一代批

    以 A1 为源株时影响株 = {A1, D1, D2, E1}；
    A2、S1（兄弟线）、F1（同温室其他植株）都不纳入。
    """
    g = {n: mk_greenhouse(client, n) for n in ("G1", "G2", "G3")}
    m = mk_mother(client, "M1", "兰科-北线", 2, g["G1"])
    origin = m["origin_plant"]["id"]
    b1 = mk_batch(client, "B1", origin, [
        {"code": "A1", "greenhouse_id": g["G1"]},
        {"code": "A2", "greenhouse_id": g["G2"]},
    ])
    a1, a2 = child_id(b1, "A1"), child_id(b1, "A2")
    b2 = mk_batch(client, "B2", a1, [
        {"code": "D1", "greenhouse_id": g["G1"]},
        {"code": "D2", "greenhouse_id": g["G2"]},
    ])
    d1 = child_id(b2, "D1")
    b3 = mk_batch(client, "B3", d1, [
        {"code": "E1", "greenhouse_id": g["G3"]},
    ])
    b4 = mk_batch(client, "B4", origin, [
        {"code": "F1", "greenhouse_id": g["G1"]},
    ])
    b5 = mk_batch(client, "B5", a2, [
        {"code": "S1", "greenhouse_id": g["G2"]},
    ])
    return {
        "g": g, "origin": origin,
        "b2": b2, "b3": b3, "b4": b4, "b5": b5,
        "A1": a1, "A2": a2, "D1": d1, "D2": child_id(b2, "D2"),
        "E1": child_id(b3, "E1"), "F1": child_id(b4, "F1"),
        "S1": child_id(b5, "S1"),
    }


def ids(detail):
    return [p["plant_id"] for p in detail["plants"]]


# ---------------------------------------------------------------- 影响清单

def test_single_source_includes_source_and_descendants_only(client, garden):
    ev = mk_event(client, [garden["A1"]])
    assert set(ids(ev)) == {garden["A1"], garden["D1"], garden["D2"], garden["E1"]}
    # 兄弟株、兄弟线后代、同温室其他植株都不纳入
    for excluded in ("A2", "S1", "F1", "origin"):
        assert garden[excluded] not in ids(ev)
    assert ev["affected_count"] == 4
    assert ev["pending_count"] == 4
    assert set(ev["pending_plant_ids"]) == set(ids(ev))
    # 源株自身标记为源株
    by_id = {p["plant_id"]: p for p in ev["plants"]}
    assert by_id[garden["A1"]]["is_source"] is True
    assert by_id[garden["D1"]]["is_source"] is False
    # 谱系信息可追溯，且不是靠温室推断
    assert by_id[garden["D1"]]["lineage"]["batch"]["parent_plant_id"] == garden["A1"]


def test_multiple_sources_union(client, garden):
    ev = mk_event(client, [garden["A1"], garden["F1"]])
    assert set(ids(ev)) == {garden["A1"], garden["D1"], garden["D2"],
                            garden["E1"], garden["F1"]}
    assert ev["source_plant_ids"] == sorted([garden["A1"], garden["F1"]])
    assert ev["affected_count"] == 5


def test_event_requires_existing_source(client, garden):
    r = client.post("/contaminations", json={"source_plant_ids": [9999]})
    assert r.status_code == 404
    r = client.post("/contaminations", json={"source_plant_ids": []})
    assert r.status_code == 422
    r = client.post("/contaminations",
                    json={"source_plant_ids": [garden["A1"], garden["A1"]]})
    assert r.status_code == 409


def test_event_code_unique(client, garden):
    mk_event(client, [garden["A1"]], code="CE1")
    r = client.post("/contaminations",
                    json={"source_plant_ids": [garden["A2"]], "code": "CE1"})
    assert r.status_code == 409
    assert "编号重复" in r.json()["detail"]


def test_append_sources_extends_list(client, garden):
    ev = mk_event(client, [garden["A1"]])
    r = client.post(f"/contaminations/{ev['id']}/sources",
                    json={"plant_ids": [garden["S1"]]})
    assert r.status_code == 200
    assert set(ids(r.json())) == {garden["A1"], garden["D1"], garden["D2"],
                                  garden["E1"], garden["S1"]}
    assert r.json()["pending_count"] == 5
    # 重复追加同一源株
    r = client.post(f"/contaminations/{ev['id']}/sources",
                    json={"plant_ids": [garden["S1"]]})
    assert r.status_code == 409


# ---------------------------------------------------------------- 处置

def test_dispositions_and_pending_count(client, garden):
    ev = mk_event(client, [garden["A1"]])
    eid = ev["id"]

    r = set_disposition(client, eid, garden["A1"], "quarantined", "温室隔离")
    assert r.status_code == 200
    r = set_disposition(client, eid, garden["D1"], "confirmed_safe")
    assert r.status_code == 200
    detail = client.get(f"/contaminations/{eid}").json()
    by_id = {p["plant_id"]: p for p in detail["plants"]}
    assert by_id[garden["A1"]]["disposition"] == "quarantined"
    assert by_id[garden["A1"]]["disposition_reason"] == "温室隔离"
    assert by_id[garden["D1"]]["disposition"] == "confirmed_safe"
    assert by_id[garden["D2"]]["disposition"] == "pending"
    assert detail["pending_count"] == 2
    assert set(detail["pending_plant_ids"]) == {garden["D2"], garden["E1"]}
    assert detail["dispositions"] == {
        "pending": sorted([garden["D2"], garden["E1"]]),
        "quarantined": [garden["A1"]],
        "confirmed_safe": [garden["D1"]],
    }

    # 改回待排查也允许
    r = set_disposition(client, eid, garden["D1"], "pending")
    assert r.status_code == 200
    assert client.get(f"/contaminations/{eid}").json()["pending_count"] == 3


def test_disposition_rejects_plant_outside_list(client, garden):
    ev = mk_event(client, [garden["A1"]])
    r = set_disposition(client, ev["id"], garden["A2"], "quarantined")
    assert r.status_code == 409
    assert "影响清单" in r.json()["detail"]
    assert client.get(f"/contaminations/{ev['id']}").json()["pending_count"] == 4


def test_disposition_unknown_status(client, garden):
    ev = mk_event(client, [garden["A1"]])
    r = set_disposition(client, ev["id"], garden["A1"], "destroyed")
    assert r.status_code == 422


def test_missing_event_404(client, garden):
    assert client.get("/contaminations/999").status_code == 404
    r = set_disposition(client, 999, garden["A1"], "pending")
    assert r.status_code == 404


def test_dispositions_isolated_per_event(client, garden):
    e1 = mk_event(client, [garden["A1"]])
    e2 = mk_event(client, [garden["F1"]])
    set_disposition(client, e1["id"], garden["A1"], "quarantined")
    # 另一事件的同一植株仍是待排查
    d2 = client.get(f"/contaminations/{e2['id']}").json()
    assert d2["pending_count"] == 1


# ---------------------------------------------------------------- 谱系更正后刷新

def test_correction_adds_new_entrant_as_pending(client, garden):
    ev = mk_event(client, [garden["A1"]])
    set_disposition(client, ev["id"], garden["D1"], "confirmed_safe")
    assert client.get(f"/contaminations/{ev['id']}").json()["pending_count"] == 3

    # B5 改为 A1 的分株 -> S1 新进入影响清单，从待排查开始
    r = client.post(f"/batches/{garden['b5']['id']}/corrections",
                    json={"new_parent_plant_id": garden["A1"], "reason": "实为 A1 分株"})
    assert r.status_code == 200
    assert r.json()["contamination_events"][0]["event_id"] == ev["id"]
    detail = client.get(f"/contaminations/{ev['id']}").json()
    assert garden["S1"] in ids(detail)
    by_id = {p["plant_id"]: p for p in detail["plants"]}
    assert by_id[garden["S1"]]["disposition"] == "pending"
    # 已有处置记录保留
    assert by_id[garden["D1"]]["disposition"] == "confirmed_safe"
    assert detail["pending_count"] == 4


def test_correction_removes_plants_but_keeps_records(client, garden):
    ev = mk_event(client, [garden["A1"]])
    eid = ev["id"]
    set_disposition(client, eid, garden["D1"], "quarantined", "隔离观察")
    set_disposition(client, eid, garden["E1"], "confirmed_safe")

    # B2 改为母株本体直接分株 -> D1、D2、E1 不再是 A1 的后代
    r = client.post(f"/batches/{garden['b2']['id']}/corrections",
                    json={"new_parent_plant_id": garden["origin"],
                          "reason": "原始记录误挂"})
    assert r.status_code == 200
    detail = client.get(f"/contaminations/{eid}").json()
    assert ids(detail) == [garden["A1"]]
    assert detail["affected_count"] == 1 and detail["pending_count"] == 1

    # 更正回来 -> 旧处置记录仍在，不被重置为待排查
    r = client.post(f"/batches/{garden['b2']['id']}/corrections",
                    json={"new_parent_plant_id": garden["A1"],
                          "reason": "恢复原始谱系"})
    assert r.status_code == 200
    detail = client.get(f"/contaminations/{eid}").json()
    assert set(ids(detail)) == {garden["A1"], garden["D1"], garden["D2"],
                                garden["E1"]}
    by_id = {p["plant_id"]: p for p in detail["plants"]}
    assert by_id[garden["D1"]]["disposition"] == "quarantined"
    assert by_id[garden["D1"]]["disposition_reason"] == "隔离观察"
    assert by_id[garden["E1"]]["disposition"] == "confirmed_safe"
    assert by_id[garden["D2"]]["disposition"] == "pending"


def test_correction_keeps_other_events_and_existing_records(client, garden):
    ev = mk_event(client, [garden["A2"]])       # 影响 {A2, S1}
    eid = ev["id"]
    set_disposition(client, eid, garden["S1"], "quarantined")

    # 更正 B2（与事件无关的分支）不应影响本事件清单
    r = client.post(f"/batches/{garden['b3']['id']}/corrections",
                    json={"new_parent_plant_id": garden["D2"], "reason": "换亲本"})
    assert r.status_code == 200
    detail = client.get(f"/contaminations/{eid}").json()
    assert set(ids(detail)) == {garden["A2"], garden["S1"]}
    assert {p["plant_id"]: p["disposition"] for p in detail["plants"]}[
        garden["S1"]] == "quarantined"

    # 更正后新登记的子株若落在源株子树内，也自动进入清单且为待排查
    new_batch = mk_batch(client, "B6", garden["A2"], [
        {"code": "N1", "greenhouse_id": garden["g"]["G3"]},
    ])
    n1 = child_id(new_batch, "N1")
    detail = client.get(f"/contaminations/{eid}").json()
    assert n1 in ids(detail)
    assert {p["plant_id"]: p["disposition"] for p in detail["plants"]}[n1] == "pending"


def test_no_environment_inference(client, garden):
    """同温室植株不因温室相同而纳入；只有谱系后代才纳入。"""
    ev = mk_event(client, [garden["A1"]])
    detail = client.get(f"/contaminations/{ev['id']}").json()
    # F1 在 G1（与 A1 同温室）但不是 A1 后代
    assert garden["F1"] not in ids(detail)
    # D2 在 G2（与兄弟株 A2 同温室），因是 A1 后代而纳入
    assert garden["D2"] in ids(detail)

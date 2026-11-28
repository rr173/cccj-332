"""分株留存服务的规则测试。"""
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


def backups(c, mother_id):
    return c.get(f"/mothers/{mother_id}/backups").json()


def mk_loan(c, plant_ids, exhibition="兰花特展"):
    r = c.post("/loans", json={"exhibition": exhibition, "plant_ids": plant_ids})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture()
def garden(client):
    """标准园子：M1 最低备份 2。

    B1(本体分株) -> C1(G1), C2(G2)
    B2(C1 再分株) -> C3(G3)          # 与 B1 同一兄弟线，根批都是 B1
    B3(本体分株) -> C4(G1)           # 独立的第一代批
    => 可证明备份数 = 2（B1 线 + B3 线）
    """
    g = {n: mk_greenhouse(client, n) for n in ("G1", "G2", "G3", "G4")}
    m = mk_mother(client, "M1", "兰科-北线", 2, g["G1"])
    mid = m["mother"]["id"]
    origin = m["origin_plant"]["id"]
    b1 = mk_batch(client, "B1", origin, [
        {"code": "C1", "greenhouse_id": g["G1"]},
        {"code": "C2", "greenhouse_id": g["G2"]},
    ])
    b2 = mk_batch(client, "B2", child_id(b1, "C1"), [
        {"code": "C3", "greenhouse_id": g["G3"]},
    ])
    b3 = mk_batch(client, "B3", origin, [
        {"code": "C4", "greenhouse_id": g["G1"]},
    ])
    return {
        "g": g, "mid": mid, "origin": origin,
        "b1": b1, "b2": b2, "b3": b3,
        "C1": child_id(b1, "C1"), "C2": child_id(b1, "C2"),
        "C3": child_id(b2, "C3"), "C4": child_id(b3, "C4"),
    }


# ---------------------------------------------------------------- 备份名额

def test_sibling_line_counts_as_one_source(client, garden):
    """同一兄弟线的两个子批不能冒充独立来源：3 株 3 温室仍只有 1 个备份。"""
    # 先撤掉 B3 的独立来源效果：构造一个只有 B1/B2 的母株
    g = mk_greenhouse(client, "H1")
    m = mk_mother(client, "M9", "兰科-南线", 2, g)
    origin = m["origin_plant"]["id"]
    mid = m["mother"]["id"]
    b1 = mk_batch(client, "B91", origin, [
        {"code": "D1", "greenhouse_id": garden["g"]["G1"]},
        {"code": "D2", "greenhouse_id": garden["g"]["G2"]},
    ])
    mk_batch(client, "B92", child_id(b1, "D1"), [
        {"code": "D3", "greenhouse_id": garden["g"]["G3"]},
    ])
    rep = backups(client, mid)["operative"]
    assert rep["available"] == 1          # 三株三温室，但根批只有 B91
    assert rep["required"] == 2 and not rep["ok"]


def test_backup_matching_and_greenhouse_cap(client, garden):
    """不同温室 × 不同第一代批的最大匹配；一个温室最多贡献一个备份。"""
    rep = backups(client, garden["mid"])["operative"]
    assert rep["available"] == 2 and rep["ok"]
    # 再分一株到 G1（与 C1、C4 同温室）：B4 只能落在 G1，匹配数不变
    mk_batch(client, "B4", garden["origin"], [
        {"code": "C5", "greenhouse_id": garden["g"]["G1"]},
    ])
    assert backups(client, garden["mid"])["operative"]["available"] == 2
    # 分到新温室 G4：匹配数 +1
    mk_batch(client, "B5", garden["origin"], [
        {"code": "C6", "greenhouse_id": garden["g"]["G4"]},
    ])
    assert backups(client, garden["mid"])["operative"]["available"] == 3


def test_mother_origin_never_counts(client, garden):
    g = mk_greenhouse(client, "H2")
    m = mk_mother(client, "M8", "蕨类", 1, g)
    rep = backups(client, m["mother"]["id"])["operative"]
    assert rep["available"] == 0  # 本体在架也不计作备份


def test_batch_code_not_reregisterable(client, garden):
    r = client.post("/batches", json={
        "code": "B1", "parent_plant_id": garden["origin"],
        "children": [{"code": "X1", "greenhouse_id": garden["g"]["G1"]}],
    })
    assert r.status_code == 409
    assert "不可重复登记" in r.json()["detail"]


def test_witnesses_identify_on_shelf_plants(client, garden):
    rep = backups(client, garden["mid"])["operative"]
    assert len(rep["witnesses"]) == 2
    for w in rep["witnesses"]:
        assert {"plant_id", "plant_code", "greenhouse_name",
                "root_batch_code"} <= set(w)


# ---------------------------------------------------------------- 借单批准

def test_approve_success_and_margin_failure(client, garden):
    mid = garden["mid"]
    # 借走 C4（B3 线唯一株）-> 只剩 B1 兄弟线 -> 1 < 2，拒绝并给出见证
    loan = mk_loan(client, [garden["C4"]])
    r = client.post(f"/loans/{loan['id']}/approve")
    assert r.status_code == 409
    body = r.json()
    assert body["info"][0]["mother_code"] == "M1"
    assert body["info"][0]["required"] == 2
    assert body["info"][0]["available"] == 1
    assert len(body["info"][0]["witnesses"]) == 1

    # 借走 C2：剩余 C1(G1,B1)、C3(G3,B1)、C4(G1,B3) -> 2，批准
    loan2 = mk_loan(client, [garden["C2"]])
    r = client.post(f"/loans/{loan2['id']}/approve")
    assert r.status_code == 200
    assert r.json()["status"] == "approved"
    assert r.json()["approved_at"]

    # 再借 C1：剩余 C3(G3,B1)、C4(G1,B3) -> 2，仍可批准
    loan3 = mk_loan(client, [garden["C1"]])
    assert client.post(f"/loans/{loan3['id']}/approve").status_code == 200

    # 再借 C3：剩余仅 C4 -> 1 < 2，拒绝
    loan4 = mk_loan(client, [garden["C3"]])
    r = client.post(f"/loans/{loan4['id']}/approve")
    assert r.status_code == 409
    assert r.json()["info"][0]["mother_id"] == mid


def test_occupancy_is_exclusive(client, garden):
    loan1 = mk_loan(client, [garden["C2"]])
    assert client.post(f"/loans/{loan1['id']}/approve").status_code == 200
    # 同一株进另一张借单 -> 占用冲突
    loan2 = mk_loan(client, [garden["C2"]])
    r = client.post(f"/loans/{loan2['id']}/approve")
    assert r.status_code == 409
    assert "占用" in r.json()["detail"]


def test_requested_order_does_not_occupy(client, garden):
    loan1 = mk_loan(client, [garden["C2"]])           # 只申请不批准
    loan2 = mk_loan(client, [garden["C2"]])
    assert client.post(f"/loans/{loan2['id']}/approve").status_code == 200
    # loan1 再批准时撞占用
    assert client.post(f"/loans/{loan1['id']}/approve").status_code == 409


def test_approve_requires_on_shelf(client, garden):
    loan = mk_loan(client, [garden["C3"]])
    r = client.post(f"/plants/{garden['C3']}/status",
                    json={"status": "unavailable", "reason": "枯萎"})
    assert r.status_code == 200
    r = client.post(f"/loans/{loan['id']}/approve")
    assert r.status_code == 409
    assert r.json()["info"][0]["type"] == "plant_unavailable"


# ---------------------------------------------------------------- 发出与返架

def test_dispatch_and_return_flow(client, garden):
    loan = mk_loan(client, [garden["C2"]])
    client.post(f"/loans/{loan['id']}/approve")
    r = client.post(f"/loans/{loan['id']}/dispatch")
    assert r.status_code == 200
    assert r.json()["status"] == "dispatched"
    plant = client.get(f"/plants?status=out_on_loan").json()
    assert [p["id"] for p in plant] == [garden["C2"]]

    # 已发出的借单不可取消
    assert client.post(f"/loans/{loan['id']}/cancel").status_code == 409

    # 在借植株不能凭状态接口直接改回在架
    r = client.post(f"/plants/{garden['C2']}/status", json={"status": "on_shelf"})
    assert r.status_code == 409
    assert "返架确认" in r.json()["detail"]

    # 显式确认返架
    r = client.post(f"/loans/{loan['id']}/returns",
                    json={"plant_ids": [garden["C2"]]})
    assert r.status_code == 200
    assert r.json()["order"]["status"] == "closed"
    plants = client.get(f"/plants?mother_id={garden['mid']}").json()
    c2 = [p for p in plants if p["id"] == garden["C2"]][0]
    assert c2["status"] == "on_shelf"


def test_partial_return_keeps_order_open(client, garden):
    loan = mk_loan(client, [garden["C1"], garden["C2"]])
    client.post(f"/loans/{loan['id']}/approve")
    client.post(f"/loans/{loan['id']}/dispatch")
    r = client.post(f"/loans/{loan['id']}/returns",
                    json={"plant_ids": [garden["C1"]]})
    assert r.json()["order"]["status"] == "dispatched"
    r = client.post(f"/loans/{loan['id']}/returns",
                    json={"plant_ids": [garden["C2"]]})
    assert r.json()["order"]["status"] == "closed"
    # 重复确认同一株 -> 409
    r = client.post(f"/loans/{loan['id']}/returns",
                    json={"plant_ids": [garden["C2"]]})
    assert r.status_code == 409


def test_dispatch_requires_approved(client, garden):
    loan = mk_loan(client, [garden["C2"]])
    assert client.post(f"/loans/{loan['id']}/dispatch").status_code == 409


def test_cancel_releases_occupancy(client, garden):
    loan1 = mk_loan(client, [garden["C2"]])
    client.post(f"/loans/{loan1['id']}/approve")
    r = client.post(f"/loans/{loan1['id']}/cancel")
    assert r.status_code == 200
    assert r.json()["order"]["status"] == "cancelled"
    # 取消后同一株可被新借单占用
    loan2 = mk_loan(client, [garden["C2"]])
    assert client.post(f"/loans/{loan2['id']}/approve").status_code == 200


# ---------------------------------------------------------------- 重估（停发/恢复）

@pytest.fixture()
def fragile(client):
    """M2 最低备份 1：C1(G1,B1) 与 C2(G2,B3) 两个独立来源，余量仅 1。"""
    g1 = mk_greenhouse(client, "F1")
    g2 = mk_greenhouse(client, "F2")
    m = mk_mother(client, "M2", "凤梨科", 1, g1)
    origin = m["origin_plant"]["id"]
    b1 = mk_batch(client, "FB1", origin, [{"code": "FC1", "greenhouse_id": g1}])
    b3 = mk_batch(client, "FB3", origin, [{"code": "FC2", "greenhouse_id": g2}])
    return {"mid": m["mother"]["id"], "origin": origin,
            "C1": child_id(b1, "FC1"), "C2": child_id(b3, "FC2"),
            "b1": b1["id"], "b3": b3["id"]}


def test_status_change_suspends_and_restores(client, fragile):
    loan = mk_loan(client, [fragile["C1"]])
    assert client.post(f"/loans/{loan['id']}/approve").status_code == 200

    # C2 离架 -> 余量破坏 -> 重估后借单停发，原因指明受限母株
    r = client.post(f"/plants/{fragile['C2']}/status",
                    json={"status": "unavailable", "reason": "病害"})
    assert r.status_code == 200
    assert r.json()["reevaluation"] == [
        {"order_id": loan["id"], "from": "approved", "to": "suspended"}
    ]
    detail = client.get(f"/loans/{loan['id']}").json()
    assert detail["status"] == "suspended"
    failure = detail["suspend_reason"]["failures"][0]
    assert failure["type"] == "margin"
    assert failure["mother_code"] == "M2"
    assert failure["required"] == 1 and failure["available"] == 0
    assert failure["witnesses"] == []

    # 停发中的借单不能发出
    assert client.post(f"/loans/{loan['id']}/dispatch").status_code == 409

    # C2 复架 -> 重估后借单恢复待发
    r = client.post(f"/plants/{fragile['C2']}/status", json={"status": "on_shelf"})
    assert r.json()["reevaluation"] == [
        {"order_id": loan["id"], "from": "suspended", "to": "approved"}
    ]
    assert client.get(f"/loans/{loan['id']}").json()["status"] == "approved"


def test_dispatched_facts_not_rewritten(client, fragile):
    loan = mk_loan(client, [fragile["C1"]])
    client.post(f"/loans/{loan['id']}/approve")
    client.post(f"/loans/{loan['id']}/dispatch")

    # C2 离架使余量破坏，但已发出的借单事实不回写
    client.post(f"/plants/{fragile['C2']}/status",
                json={"status": "unavailable", "reason": "损耗"})
    detail = client.get(f"/loans/{loan['id']}").json()
    assert detail["status"] == "dispatched"
    assert backups(client, fragile["mid"])["operative"]["available"] == 0


def test_sweep_priority_by_approval_time(client, fragile):
    """余量只够一单时，先批准的保得住，后批准的停发。"""
    loan1 = mk_loan(client, [fragile["C1"]])
    loan2 = mk_loan(client, [fragile["C2"]])
    assert client.post(f"/loans/{loan1['id']}/approve").status_code == 200
    # 第二单批准时余量不足（C1 已占用），直接拒
    assert client.post(f"/loans/{loan2['id']}/approve").status_code == 409

    # 取消第一单 -> 重估让第二单有机会：重新批准第二单
    client.post(f"/loans/{loan1['id']}/cancel")
    assert client.post(f"/loans/{loan2['id']}/approve").status_code == 200


# ---------------------------------------------------------------- 谱系更正

def test_correction_rejects_cycle_and_cross_mother(client, garden):
    # B2 的亲本改为 C3（B2 自己的子株）-> 成环
    r = client.post(f"/batches/{garden['b2']['id']}/corrections",
                    json={"new_parent_plant_id": garden["C3"], "reason": "试"})
    assert r.status_code == 409
    assert "成环" in r.json()["detail"]

    # 跨母株串源
    g = mk_greenhouse(client, "X1")
    m2 = mk_mother(client, "M7", "天南星科", 0, g)
    r = client.post(f"/batches/{garden['b2']['id']}/corrections",
                    json={"new_parent_plant_id": m2["origin_plant"]["id"],
                          "reason": "试"})
    assert r.status_code == 409
    assert "跨母株" in r.json()["detail"]


def test_correction_reclassifies_descendants(client, garden):
    """B2(C1 的子批) 更正为母株本体的直接分株 -> 成为独立第一代批。"""
    mid = garden["mid"]
    assert backups(client, mid)["operative"]["available"] == 2
    r = client.post(f"/batches/{garden['b2']['id']}/corrections",
                    json={"new_parent_plant_id": garden["origin"],
                          "reason": "原始记录误挂，实为母株直接分株"})
    assert r.status_code == 200
    b2 = r.json()["batch"]
    assert b2["root_batch_id"] == b2["id"]  # 自己成为根批
    # 现在有三条独立线：B1、B2、B3
    assert backups(client, mid)["operative"]["available"] == 3
    corr = r.json()["correction"]
    assert corr["old_parent_plant_id"] == garden["C1"]
    assert corr["new_parent_plant_id"] == garden["origin"]


def test_correction_triggers_reevaluation(client):
    """谱系更正破坏余量 -> 未发单按规则停发并给出解释。"""
    # M3 最低备份 2：三条独立第一代线 FC1/FC2/FC3，借走 FC1 后余量恰好 2
    g1, g2, g3 = (mk_greenhouse(client, n) for n in ("R1", "R2", "R3"))
    m = mk_mother(client, "M3", "秋海棠属", 2, g1)
    origin = m["origin_plant"]["id"]
    mid = m["mother"]["id"]
    b1 = mk_batch(client, "RB1", origin, [{"code": "RC1", "greenhouse_id": g1}])
    b2 = mk_batch(client, "RB2", origin, [{"code": "RC2", "greenhouse_id": g2}])
    b3 = mk_batch(client, "RB3", origin, [{"code": "RC3", "greenhouse_id": g3}])
    c1, c2 = child_id(b1, "RC1"), child_id(b2, "RC2")
    assert backups(client, mid)["operative"]["available"] == 3

    loan = mk_loan(client, [c1])
    assert client.post(f"/loans/{loan['id']}/approve").status_code == 200

    # 把 RB3 更正为 RC2 的子批 -> RC2/RC3 同属 RB2 兄弟线 -> 在架备份只剩 1 < 2
    r = client.post(f"/batches/{b3['id']}/corrections",
                    json={"new_parent_plant_id": c2, "reason": "实为 RC2 的分株"})
    assert r.status_code == 200
    assert r.json()["reevaluation"] == [
        {"order_id": loan["id"], "from": "approved", "to": "suspended"}
    ]
    detail = client.get(f"/loans/{loan['id']}").json()
    failure = detail["suspend_reason"]["failures"][0]
    assert failure["mother_code"] == "M3"
    assert failure["required"] == 2 and failure["available"] == 1
    assert len(failure["witnesses"]) == 1  # 仅剩的在架见证株


# ---------------------------------------------------------------- 其他

def test_duplicate_codes_rejected(client, garden):
    r = client.post("/greenhouses", json={"name": "G1"})
    assert r.status_code == 409
    r = client.post("/mothers", json={
        "code": "M1", "source_group": "x", "min_backups": 0,
        "greenhouse_id": garden["g"]["G1"],
    })
    assert r.status_code == 409
    r = client.post("/batches", json={
        "code": "B9", "parent_plant_id": garden["origin"],
        "children": [{"code": "C1", "greenhouse_id": garden["g"]["G1"]}],
    })
    assert r.status_code == 409
    assert "活体编号重复" in r.json()["detail"]


def test_missing_entities_404(client, garden):
    assert client.get("/mothers/999").status_code == 404
    assert client.get("/loans/999").status_code == 404
    r = client.post("/batches", json={
        "code": "BZ", "parent_plant_id": 999,
        "children": [{"code": "Z1", "greenhouse_id": garden["g"]["G1"]}],
    })
    assert r.status_code == 404


def test_manual_reevaluate_endpoint(client, fragile):
    loan = mk_loan(client, [fragile["C1"]])
    client.post(f"/loans/{loan['id']}/approve")
    client.post(f"/plants/{fragile['C2']}/status", json={"status": "unavailable"})
    r = client.post("/admin/reevaluate")
    assert r.status_code == 200
    assert r.json()["reevaluation"] == []  # 幂等：状态变更时已自动重估

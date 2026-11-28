"""分株留存领域逻辑：备份名额证明、借单占用、谱系更正、未发单重估。

只管理活体编号与承诺，不涉及任何基因操作。

关键规则实现：
- 备份 = 已确认在架、非母株本体、未被借单占用的植株，
  在 (温室 × 原母株之后第一代分株批) 上的最大二部匹配数。
  同一温室对同一母株最多贡献一个备份；同一兄弟线的子批共享根批，
  不能冒充独立来源；母株本体永远不计入。
- 借单占用 = 已批准待发(approved)借单的全部植株 + 已发(dispatched)借单中
  尚未确认返架的植株。
- 批准/发出都要证明：扣掉本单及所有待发、已发植株后，每个涉及母株仍达标。
- 余量被破坏时重估所有未发单（approved/suspended），按 (批准时间, 单号)
  顺序重新尝试占用：保得住则保，其余停发并记录受限母株与在架见证株；
  已发出的借单事实不回写。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone


class DomainError(Exception):
    """业务规则冲突，status_code 映射为 HTTP 状态码。"""

    def __init__(self, status_code: int, message: str, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# ---------------------------------------------------------------- 基础读取

def get_or_404(conn, table: str, rid: int, label: str):
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
    if row is None:
        raise DomainError(404, f"{label}不存在: id={rid}")
    return row


def order_items(conn, order_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT plant_id FROM loan_items WHERE order_id = ? ORDER BY plant_id",
        (order_id,),
    ).fetchall()
    return [r["plant_id"] for r in rows]


def involved_mothers(conn, plant_ids: list[int]) -> set[int]:
    if not plant_ids:
        return set()
    marks = ",".join("?" * len(plant_ids))
    rows = conn.execute(
        f"SELECT DISTINCT mother_id FROM plants WHERE id IN ({marks})", plant_ids
    ).fetchall()
    return {r["mother_id"] for r in rows}


# ---------------------------------------------------------------- 备份名额

def max_backup_matching(candidates: list[dict]):
    """候选植株 -> (可证明备份数, 见证植株列表)。

    每株候选植株在 (温室, 第一代来源批) 之间提供一条边；
    备份要求温室两两不同、来源批两两不同，即求最大二部匹配（Kuhn 增广路）。
    """
    adj: dict[int, list[int]] = {}
    plant_for: dict[tuple[int, int], dict] = {}
    for c in candidates:
        g, b = c["greenhouse_id"], c["root_batch_id"]
        adj.setdefault(g, [])
        if b not in adj[g]:
            adj[g].append(b)
        plant_for.setdefault((g, b), c)

    match_batch_to_gh: dict[int, int] = {}

    def augment(g: int, seen: set[int]) -> bool:
        for b in adj[g]:
            if b in seen:
                continue
            seen.add(b)
            if b not in match_batch_to_gh or augment(match_batch_to_gh[b], seen):
                match_batch_to_gh[b] = g
                return True
        return False

    for g in sorted(adj):
        augment(g, set())

    witnesses = [plant_for[(g, b)] for b, g in sorted(match_batch_to_gh.items())]
    return len(match_batch_to_gh), witnesses


def backup_candidates(conn, mother_id: int, excluded: set[int]) -> list[dict]:
    """某母株的备份候选：已确认在架、非母株本体、未在排除集合中的后代植株。"""
    rows = conn.execute(
        """
        SELECT p.id AS plant_id, p.code AS plant_code,
               p.greenhouse_id, g.name AS greenhouse_name,
               b.root_batch_id, rb.code AS root_batch_code
        FROM plants p
        JOIN greenhouses g ON g.id = p.greenhouse_id
        JOIN batches b      ON b.id = p.batch_id
        JOIN batches rb     ON rb.id = b.root_batch_id
        WHERE p.mother_id = ?
          AND p.is_mother_origin = 0     -- 原母株自身不能计作备份
          AND p.status = 'on_shelf'      -- 已确认在架
        ORDER BY p.id
        """,
        (mother_id,),
    ).fetchall()
    return [dict(r) for r in rows if r["plant_id"] not in excluded]


def mother_margin(conn, mother_id: int, excluded: set[int]) -> dict:
    m = get_or_404(conn, "mothers", mother_id, "母株")
    candidates = backup_candidates(conn, mother_id, excluded)
    count, witnesses = max_backup_matching(candidates)
    return {
        "mother_id": mother_id,
        "mother_code": m["code"],
        "source_group": m["source_group"],
        "required": m["min_backups"],
        "available": count,
        "ok": count >= m["min_backups"],
        "witnesses": witnesses,
    }


def margin_failures(conn, mother_ids, excluded: set[int]) -> list[dict]:
    """对涉及的每个母株验证备份名额，返回不达标者（含在架见证株）。"""
    failures = []
    for mid in sorted(mother_ids):
        st = mother_margin(conn, mid, excluded)
        if not st["ok"]:
            failures.append({
                "type": "margin",
                "mother_id": st["mother_id"],
                "mother_code": st["mother_code"],
                "required": st["required"],
                "available": st["available"],
                "witnesses": st["witnesses"],
            })
    return failures


def occupied_elsewhere(conn, exclude_order_id: int | None = None) -> set[int]:
    """被承诺占用的植株：待发借单的全部植株 + 已发借单未确认返架的植株。"""
    sql = """
        SELECT DISTINCT li.plant_id FROM loan_items li
        JOIN loan_orders o ON o.id = li.order_id
        WHERE o.status IN ('approved', 'dispatched') AND li.returned_at IS NULL
    """
    args: list = []
    if exclude_order_id is not None:
        sql += " AND o.id != ?"
        args.append(exclude_order_id)
    return {r["plant_id"] for r in conn.execute(sql, args)}


def dispatched_unreturned(conn) -> set[int]:
    rows = conn.execute(
        """
        SELECT li.plant_id FROM loan_items li
        JOIN loan_orders o ON o.id = li.order_id
        WHERE o.status = 'dispatched' AND li.returned_at IS NULL
        """
    ).fetchall()
    return {r["plant_id"] for r in rows}


# ---------------------------------------------------------------- 登记

def create_greenhouse(conn, name: str) -> dict:
    if conn.execute("SELECT 1 FROM greenhouses WHERE name = ?", (name,)).fetchone():
        raise DomainError(409, f"温室名称重复: {name}")
    cur = conn.execute("INSERT INTO greenhouses(name) VALUES (?)", (name,))
    return dict(get_or_404(conn, "greenhouses", cur.lastrowid, "温室"))


def create_mother(conn, code: str, source_group: str, min_backups: int,
                  greenhouse_id: int, origin_plant_code: str | None = None) -> dict:
    get_or_404(conn, "greenhouses", greenhouse_id, "温室")
    if conn.execute("SELECT 1 FROM mothers WHERE code = ?", (code,)).fetchone():
        raise DomainError(409, f"母株编号重复: {code}")
    origin_code = origin_plant_code or f"{code}-M0"
    if conn.execute("SELECT 1 FROM plants WHERE code = ?", (origin_code,)).fetchone():
        raise DomainError(409, f"活体编号重复: {origin_code}")
    ts = now_iso()
    mid = conn.execute(
        "INSERT INTO mothers(code, source_group, min_backups) VALUES (?,?,?)",
        (code, source_group, min_backups),
    ).lastrowid
    conn.execute(
        """INSERT INTO plants(code, mother_id, batch_id, is_mother_origin,
                              greenhouse_id, status, created_at)
           VALUES (?,?,NULL,1,?,'on_shelf',?)""",
        (origin_code, mid, greenhouse_id, ts),
    )
    origin = conn.execute(
        "SELECT * FROM plants WHERE mother_id = ? AND is_mother_origin = 1", (mid,)
    ).fetchone()
    return {"mother": dict(get_or_404(conn, "mothers", mid, "母株")),
            "origin_plant": dict(origin)}


def register_batch(conn, code: str, parent_plant_id: int, children: list[dict]) -> dict:
    """登记一次分株：一个来源批 + 若干子株。批编号不可重复登记。"""
    if conn.execute("SELECT 1 FROM batches WHERE code = ?", (code,)).fetchone():
        raise DomainError(409, f"来源批不可重复登记: {code}")
    parent = get_or_404(conn, "plants", parent_plant_id, "亲本植株")
    mother_id = parent["mother_id"]  # 母株由亲本推导，登记时不可能跨母株
    ts = now_iso()
    batch_id = conn.execute(
        """INSERT INTO batches(code, mother_id, parent_plant_id, root_batch_id, created_at)
           VALUES (?,?,?,NULL,?)""",
        (code, mother_id, parent_plant_id, ts),
    ).lastrowid
    if parent["is_mother_origin"]:
        root_id = batch_id  # 母株之后第一代分株批
    else:
        parent_batch = get_or_404(conn, "batches", parent["batch_id"], "亲本来源批")
        root_id = parent_batch["root_batch_id"]  # 后代归入同一兄弟线根批
    conn.execute("UPDATE batches SET root_batch_id = ? WHERE id = ?", (root_id, batch_id))
    seen_codes: set[str] = set()
    for ch in children:
        get_or_404(conn, "greenhouses", ch["greenhouse_id"], "温室")
        if ch["code"] in seen_codes:
            raise DomainError(409, f"同一批内活体编号重复: {ch['code']}")
        seen_codes.add(ch["code"])
        if conn.execute("SELECT 1 FROM plants WHERE code = ?", (ch["code"],)).fetchone():
            raise DomainError(409, f"活体编号重复: {ch['code']}")
        conn.execute(
            """INSERT INTO plants(code, mother_id, batch_id, is_mother_origin,
                                  greenhouse_id, status, created_at)
               VALUES (?,?,?,0,?,'on_shelf',?)""",
            (ch["code"], mother_id, batch_id, ch["greenhouse_id"], ts),
        )
    return batch_detail(conn, batch_id)


def batch_detail(conn, batch_id: int) -> dict:
    b = dict(get_or_404(conn, "batches", batch_id, "来源批"))
    plants = conn.execute(
        "SELECT * FROM plants WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()
    b["plants"] = [dict(p) for p in plants]
    return b


# ---------------------------------------------------------------- 谱系更正

def recompute_roots(conn, mother_id: int) -> None:
    """更正后重算该母株所有批的根批（不动点迭代，谱系无环故必收敛）。"""
    for _ in range(10000):
        rows = conn.execute(
            """
            SELECT b.id, b.root_batch_id, p.is_mother_origin, p.batch_id AS parent_batch_id
            FROM batches b JOIN plants p ON p.id = b.parent_plant_id
            WHERE b.mother_id = ?
            """,
            (mother_id,),
        ).fetchall()
        roots = {r["id"]: r["root_batch_id"] for r in rows}
        changed = False
        for r in rows:
            want = r["id"] if r["is_mother_origin"] else roots[r["parent_batch_id"]]
            if r["root_batch_id"] != want:
                conn.execute(
                    "UPDATE batches SET root_batch_id = ? WHERE id = ?", (want, r["id"])
                )
                changed = True
        if not changed:
            return
    raise DomainError(500, "谱系根批重算未收敛")


def correct_lineage(conn, batch_id: int, new_parent_plant_id: int, reason: str) -> dict:
    """登记一条明确的谱系更正：改来源批的亲本。不得成环、不得跨母株串源。"""
    b = get_or_404(conn, "batches", batch_id, "来源批")
    new_parent = get_or_404(conn, "plants", new_parent_plant_id, "新亲本植株")
    if new_parent["mother_id"] != b["mother_id"]:
        raise DomainError(
            409, "谱系更正不能跨母株串出来源",
            {"batch_mother_id": b["mother_id"],
             "new_parent_mother_id": new_parent["mother_id"]},
        )
    if new_parent_plant_id == b["parent_plant_id"]:
        raise DomainError(409, "新亲本与原登记一致，无需更正")
    # 成环检测：沿新亲本的谱系向上走，遇到本批即成环
    cur = new_parent
    while cur["batch_id"] is not None:
        if cur["batch_id"] == batch_id:
            raise DomainError(
                409, "谱系更正会成环：新亲本是本批的后代",
                {"batch_id": batch_id, "new_parent_plant_id": new_parent_plant_id},
            )
        parent_batch = get_or_404(conn, "batches", cur["batch_id"], "来源批")
        cur = get_or_404(conn, "plants", parent_batch["parent_plant_id"], "植株")

    old_parent = b["parent_plant_id"]
    conn.execute(
        "UPDATE batches SET parent_plant_id = ? WHERE id = ?",
        (new_parent_plant_id, batch_id),
    )
    recompute_roots(conn, b["mother_id"])
    ts = now_iso()
    cid = conn.execute(
        """INSERT INTO lineage_corrections(batch_id, old_parent_plant_id,
                                           new_parent_plant_id, reason, created_at)
           VALUES (?,?,?,?,?)""",
        (batch_id, old_parent, new_parent_plant_id, reason, ts),
    ).lastrowid
    changes = reevaluate(conn)  # 谱系更正可能破坏余量 -> 重估未发单
    contamination = refresh_events(conn)  # 影响清单按更正后的谱系刷新
    return {
        "correction": dict(get_or_404(conn, "lineage_corrections", cid, "更正记录")),
        "batch": batch_detail(conn, batch_id),
        "reevaluation": changes,
        "contamination_events": contamination,
    }


# ---------------------------------------------------------------- 植株状态

def set_plant_status(conn, plant_id: int, status: str, reason: str | None = None) -> dict:
    """在架状态变更。在借植株只能经借单返架确认回到在架，不能凭展期结束默认。"""
    p = get_or_404(conn, "plants", plant_id, "植株")
    if status == "on_shelf":
        if p["status"] == "out_on_loan":
            raise DomainError(
                409, "在借植株只能经借单返架确认登记在架，抵达事实不能凭展期结束默认",
                {"plant_id": plant_id, "plant_code": p["code"]},
            )
        if p["status"] == "on_shelf":
            return {"plant": dict(p), "reevaluation": []}
    elif p["status"] == "unavailable":
        return {"plant": dict(p), "reevaluation": []}
    conn.execute(
        "UPDATE plants SET status = ?, status_reason = ? WHERE id = ?",
        (status, reason, plant_id),
    )
    changes = reevaluate(conn)  # 在架状态可能破坏余量 -> 重估未发单
    return {"plant": dict(get_or_404(conn, "plants", plant_id, "植株")),
            "reevaluation": changes}


# ---------------------------------------------------------------- 借单

def create_loan(conn, exhibition: str, plant_ids: list[int], note: str | None = None) -> dict:
    if len(set(plant_ids)) != len(plant_ids):
        raise DomainError(409, "同一借单内植株重复")
    for pid in plant_ids:
        get_or_404(conn, "plants", pid, "植株")
    ts = now_iso()
    oid = conn.execute(
        "INSERT INTO loan_orders(exhibition, note, status, created_at) VALUES (?,?,'requested',?)",
        (exhibition, note, ts),
    ).lastrowid
    for pid in plant_ids:
        conn.execute(
            "INSERT INTO loan_items(order_id, plant_id) VALUES (?,?)", (oid, pid)
        )
    return order_detail(conn, oid)


def approve_loan(conn, order_id: int) -> dict:
    """批准：扣掉本单及所有待发、已发植株后，每个涉及母株仍须达到备份名额。"""
    o = get_or_404(conn, "loan_orders", order_id, "借单")
    if o["status"] not in ("requested", "suspended"):
        raise DomainError(409, f"当前状态不可批准: {o['status']}")
    items = order_items(conn, order_id)

    problems = []
    for pid in items:
        p = get_or_404(conn, "plants", pid, "植株")
        if p["status"] != "on_shelf":
            problems.append({"type": "plant_unavailable", "plant_id": pid,
                             "plant_code": p["code"], "status": p["status"]})
    if problems:
        raise DomainError(409, "借单内植株未全部确认在架", problems)

    occupied = occupied_elsewhere(conn, exclude_order_id=order_id)
    clash = sorted(occupied & set(items))
    if clash:
        marks = ",".join("?" * len(clash))
        rows = conn.execute(
            f"SELECT id, code FROM plants WHERE id IN ({marks})", clash
        ).fetchall()
        raise DomainError(
            409, "植株已被其他待发或已发借单占用",
            [{"plant_id": r["id"], "plant_code": r["code"]} for r in rows],
        )

    excluded = occupied | set(items)  # 扣掉本单及所有待发、已发的株
    failures = margin_failures(conn, involved_mothers(conn, items), excluded)
    if failures:
        raise DomainError(409, "扣除本单及所有待发、已发植株后，备份名额不足", failures)

    ts = now_iso()
    conn.execute(
        """UPDATE loan_orders
           SET status = 'approved',
               approved_at = COALESCE(approved_at, ?),  -- 保留首次批准时间
               suspend_reason = NULL
           WHERE id = ?""",
        (ts, order_id),
    )
    return order_detail(conn, order_id)


def dispatch_loan(conn, order_id: int):
    """发出：在同一确认（事务）中重核余量并逐株确证，整单原子发出。

    返回 (ok, payload)；失败时先重估未发单再返回错误说明。
    """
    o = get_or_404(conn, "loan_orders", order_id, "借单")
    if o["status"] != "approved":
        raise DomainError(409, f"仅待发借单可发出，当前状态: {o['status']}")
    items = order_items(conn, order_id)

    problems = []
    for pid in items:
        p = get_or_404(conn, "plants", pid, "植株")
        if p["status"] != "on_shelf":
            problems.append({"type": "plant_unavailable", "plant_id": pid,
                             "plant_code": p["code"], "status": p["status"]})
    occupied = occupied_elsewhere(conn, exclude_order_id=order_id)
    excluded = occupied | set(items)
    failures = margin_failures(conn, involved_mothers(conn, items), excluded)

    if problems or failures:
        changes = reevaluate(conn)  # 余量已被破坏：当场重估，停发保不住的未发单
        return False, {
            "detail": "发出前重核未通过，整单未发出",
            "plant_problems": problems,
            "margin_failures": failures,
            "reevaluation": changes,
        }

    ts = now_iso()
    conn.execute(
        "UPDATE loan_orders SET status = 'dispatched', dispatched_at = ? WHERE id = ?",
        (ts, order_id),
    )
    marks = ",".join("?" * len(items))
    conn.execute(
        f"UPDATE plants SET status = 'out_on_loan', status_reason = '借单#{order_id}发出' "
        f"WHERE id IN ({marks})",
        items,
    )
    return True, order_detail(conn, order_id)


def cancel_loan(conn, order_id: int) -> dict:
    """原单若未发可取消；取消释放占用并触发重估。"""
    o = get_or_404(conn, "loan_orders", order_id, "借单")
    if o["status"] not in ("requested", "approved", "suspended"):
        raise DomainError(409, f"已发出的借单不可取消，当前状态: {o['status']}")
    conn.execute(
        "UPDATE loan_orders SET status = 'cancelled', suspend_reason = NULL WHERE id = ?",
        (order_id,),
    )
    changes = reevaluate(conn)
    return {"order": order_detail(conn, order_id), "reevaluation": changes}


def confirm_returns(conn, order_id: int, plant_ids: list[int]) -> dict:
    """确认返架：只记录已确认返架的植株，抵达事实不能凭展期结束默认。"""
    o = get_or_404(conn, "loan_orders", order_id, "借单")
    if o["status"] != "dispatched":
        raise DomainError(409, f"仅已发出的借单可登记返架，当前状态: {o['status']}")
    ts = now_iso()
    for pid in plant_ids:
        item = conn.execute(
            "SELECT * FROM loan_items WHERE order_id = ? AND plant_id = ?",
            (order_id, pid),
        ).fetchone()
        if item is None:
            raise DomainError(409, "植株不属于本借单", {"plant_id": pid})
        if item["returned_at"] is not None:
            raise DomainError(409, "该株已登记返架，不能重复确认", {"plant_id": pid})
        p = get_or_404(conn, "plants", pid, "植株")
        if p["status"] != "out_on_loan":
            raise DomainError(
                409, "植株当前不在借出状态，无法确认返架",
                {"plant_id": pid, "plant_code": p["code"], "status": p["status"]},
            )
        conn.execute(
            "UPDATE loan_items SET returned_at = ? WHERE order_id = ? AND plant_id = ?",
            (ts, order_id, pid),
        )
        conn.execute(
            "UPDATE plants SET status = 'on_shelf', status_reason = ? WHERE id = ?",
            (f"借单#{order_id}返架确认", pid),
        )
    remaining = conn.execute(
        "SELECT COUNT(*) AS c FROM loan_items WHERE order_id = ? AND returned_at IS NULL",
        (order_id,),
    ).fetchone()["c"]
    if remaining == 0:
        conn.execute("UPDATE loan_orders SET status = 'closed' WHERE id = ?", (order_id,))
    changes = reevaluate(conn)  # 返架释放植株，停发单可能重新保得住
    return {"order": order_detail(conn, order_id), "reevaluation": changes}


# ---------------------------------------------------------------- 未发单重估

def reevaluate(conn) -> list[dict]:
    """所有未发单（approved/suspended）按批准时间、单号顺序重新尝试占用。

    保得住则保（approved），保不住则停发（suspended）并记录受限母株与
    在架见证株；已发出的借单事实不回写。本函数幂等。
    """
    ts = now_iso()
    gone = dispatched_unreturned(conn)  # 已发未返架的株始终扣除
    orders = conn.execute(
        """SELECT * FROM loan_orders
           WHERE status IN ('approved', 'suspended')
           ORDER BY approved_at, id"""
    ).fetchall()
    kept: set[int] = set()
    changes: list[dict] = []
    for o in orders:
        items = order_items(conn, o["id"])
        failures: list[dict] = []
        for pid in items:
            p = get_or_404(conn, "plants", pid, "植株")
            if p["status"] != "on_shelf":
                failures.append({"type": "plant_unavailable", "plant_id": pid,
                                 "plant_code": p["code"], "status": p["status"]})
        excluded = gone | kept | set(items)
        failures += margin_failures(conn, involved_mothers(conn, items), excluded)

        if failures:
            reason = {"at": ts, "failures": failures}
            if o["status"] != "suspended":
                changes.append({"order_id": o["id"], "from": o["status"], "to": "suspended"})
            conn.execute(
                "UPDATE loan_orders SET status = 'suspended', suspend_reason = ? WHERE id = ?",
                (json.dumps(reason, ensure_ascii=False), o["id"]),
            )
        else:
            if o["status"] != "approved":
                changes.append({"order_id": o["id"], "from": o["status"], "to": "approved"})
            conn.execute(
                "UPDATE loan_orders SET status = 'approved', suspend_reason = NULL WHERE id = ?",
                (o["id"],),
            )
            kept |= set(items)
    return changes


# ---------------------------------------------------------------- 污染事件

DISPOSITION_PENDING = "pending"
DISPOSITION_QUARANTINED = "quarantined"
DISPOSITION_SAFE = "confirmed_safe"
DISPOSITIONS = (DISPOSITION_PENDING, DISPOSITION_QUARANTINED, DISPOSITION_SAFE)


def descendants_by_lineage(conn, root_ids: set[int]) -> set[int]:
    """沿分株谱系求源株及其全部后代。

    只按 plants / batches 的父子关系向下推导，不推断温室或其他传播方式：
    - 源株自身的所有子批中的植株是后代；
    - 后代植株再分株的子批继续向下；
    - 兄弟株（同一亲本的其他子株）不在源株的子树内，不会被纳入。
    """
    affected: set[int] = set(root_ids)
    if not affected:
        return affected
    # 逐层向下扩展：每轮取 frontier 中植株的子批，再加入其全部子株。
    # 谱系无环由更正校验保证；已纳入集合防止异常数据造成死循环。
    frontier = set(root_ids)
    while frontier:
        marks = ",".join("?" * len(frontier))
        rows = conn.execute(
            f"""SELECT p.id AS plant_id
                FROM batches b JOIN plants p ON p.batch_id = b.id
                WHERE b.parent_plant_id IN ({marks})""",
            list(frontier),
        ).fetchall()
        next_frontier: set[int] = set()
        for r in rows:
            pid = r["plant_id"]
            if pid not in affected:
                affected.add(pid)
                next_frontier.add(pid)
        frontier = next_frontier
    return affected


def event_source_ids(conn, event_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT plant_id FROM contamination_sources WHERE event_id = ? ORDER BY plant_id",
        (event_id,),
    ).fetchall()
    return [r["plant_id"] for r in rows]


def event_affected_ids(conn, event_id: int) -> set[int]:
    return descendants_by_lineage(conn, set(event_source_ids(conn, event_id)))


def _ensure_disposition(conn, event_id: int, plant_id: int) -> None:
    """新进入影响清单且尚无处置记录的植株：建立 pending 初始记录。"""
    exists = conn.execute(
        "SELECT 1 FROM contamination_dispositions WHERE event_id = ? AND plant_id = ?",
        (event_id, plant_id),
    ).fetchone()
    if exists:
        return
    ts = now_iso()
    conn.execute(
        """INSERT INTO contamination_dispositions(event_id, plant_id, status,
                                                   reason, updated_at)
           VALUES (?,?,'pending',NULL,?)""",
        (event_id, plant_id, ts),
    )
    conn.execute(
        """INSERT INTO contamination_disposition_changes(
               event_id, plant_id, old_status, new_status, reason, created_at)
           VALUES (?,?,NULL,'pending',NULL,?)""",
        (event_id, plant_id, ts),
    )


def sync_event_affected(conn, event_id: int) -> set[int]:
    """按当前谱系刷新影响清单与处置底账。

    - 影响清单始终由当前谱系实时计算，不落库；
    - 对进入清单且从无处置记录的植株补一条 pending 基线，保证"新进入
      清单的植株从待排查开始"；
    - 已有处置记录一律保留，即使植株暂时离开清单；重新进入后沿用。
    """
    affected = event_affected_ids(conn, event_id)
    for pid in sorted(affected):
        _ensure_disposition(conn, event_id, pid)
    return affected


def create_contamination_event(conn, source_plant_ids: list[int],
                               code: str | None = None,
                               note: str | None = None) -> dict:
    if not source_plant_ids:
        raise DomainError(409, "污染事件必须至少记录一个源株")
    if len(set(source_plant_ids)) != len(source_plant_ids):
        raise DomainError(409, "同一事件的源株重复")
    if code is not None:
        if conn.execute(
            "SELECT 1 FROM contamination_events WHERE code = ?", (code,)
        ).fetchone():
            raise DomainError(409, f"污染事件编号重复: {code}")
    for pid in source_plant_ids:
        get_or_404(conn, "plants", pid, "源株")
    ts = now_iso()
    eid = conn.execute(
        "INSERT INTO contamination_events(code, note, created_at) VALUES (?,?,?)",
        (code, note, ts),
    ).lastrowid
    for pid in source_plant_ids:
        conn.execute(
            "INSERT INTO contamination_sources(event_id, plant_id) VALUES (?,?)",
            (eid, pid),
        )
    sync_event_affected(conn, eid)
    return event_detail(conn, eid)


def add_event_sources(conn, event_id: int, source_plant_ids: list[int]) -> dict:
    """为一个已登记事件追加源株；影响清单按当前谱系立即扩展。"""
    get_or_404(conn, "contamination_events", event_id, "污染事件")
    if not source_plant_ids:
        raise DomainError(409, "追加源株不能为空")
    if len(set(source_plant_ids)) != len(source_plant_ids):
        raise DomainError(409, "追加的源株重复")
    for pid in source_plant_ids:
        get_or_404(conn, "plants", pid, "源株")
        if conn.execute(
            "SELECT 1 FROM contamination_sources WHERE event_id = ? AND plant_id = ?",
            (event_id, pid),
        ).fetchone():
            raise DomainError(409, "该植株已是本事件源株",
                              {"event_id": event_id, "plant_id": pid})
    for pid in source_plant_ids:
        conn.execute(
            "INSERT INTO contamination_sources(event_id, plant_id) VALUES (?,?)",
            (event_id, pid),
        )
    sync_event_affected(conn, event_id)
    return event_detail(conn, event_id)


def set_disposition(conn, event_id: int, plant_id: int, status: str,
                    reason: str | None = None) -> dict:
    """记录一株影响株的处置状态。只允许当前影响清单内的植株。"""
    if status not in DISPOSITIONS:
        raise DomainError(409, f"未知处置状态: {status}",
                          {"allowed": list(DISPOSITIONS)})
    get_or_404(conn, "contamination_events", event_id, "污染事件")
    affected = sync_event_affected(conn, event_id)
    if plant_id not in affected:
        raise DomainError(
            409, "植株不在本事件当前影响清单内，不能登记处置",
            {"event_id": event_id, "plant_id": plant_id},
        )
    old = conn.execute(
        "SELECT status FROM contamination_dispositions WHERE event_id = ? AND plant_id = ?",
        (event_id, plant_id),
    ).fetchone()
    old_status = old["status"] if old else None
    ts = now_iso()
    conn.execute(
        """UPDATE contamination_dispositions
           SET status = ?, reason = ?, updated_at = ?
           WHERE event_id = ? AND plant_id = ?""",
        (status, reason, ts, event_id, plant_id),
    )
    if old_status != status:
        conn.execute(
            """INSERT INTO contamination_disposition_changes(
                   event_id, plant_id, old_status, new_status, reason, created_at)
               VALUES (?,?,?,?,?,?)""",
            (event_id, plant_id, old_status, status, reason, ts),
        )
    return event_detail(conn, event_id)


def line_of(conn, plant_id: int) -> dict:
    """植株的谱系溯源：所在批与批亲本，便于说明影响关系。"""
    p = get_or_404(conn, "plants", plant_id, "植株")
    out = {
        "id": p["id"], "code": p["code"], "mother_id": p["mother_id"],
        "batch_id": p["batch_id"], "is_mother_origin": bool(p["is_mother_origin"]),
    }
    if p["batch_id"] is not None:
        b = conn.execute(
            """SELECT b.id, b.code, b.parent_plant_id, p.code AS parent_plant_code
               FROM batches b JOIN plants p ON p.id = b.parent_plant_id
               WHERE b.id = ?""",
            (p["batch_id"],),
        ).fetchone()
        if b:
            out["batch"] = {
                "id": b["id"], "code": b["code"],
                "parent_plant_id": b["parent_plant_id"],
                "parent_plant_code": b["parent_plant_code"],
            }
    return out


def event_detail(conn, event_id: int) -> dict:
    """事件当前影响清单与待排查数量。

    只读：清单按当前谱系计算；清单内没有处置记录的植株视为 pending。
    处置只读取当前影响清单内植株的处置记录；清单外植株即使留有旧记录
    也不计入，重新进入清单后沿用旧处置（无记录则从 pending 开始）。
    """
    e = dict(get_or_404(conn, "contamination_events", event_id, "污染事件"))
    source_ids = event_source_ids(conn, event_id)
    affected = event_affected_ids(conn, event_id)
    disposition_rows = {
        r["plant_id"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM contamination_dispositions WHERE event_id = ?", (event_id,)
        ).fetchall()
    }

    items = []
    for pid in sorted(affected):
        d = disposition_rows.get(pid)
        appears = d is not None
        items.append({
            "plant_id": pid,
            "disposition": d["status"] if appears else DISPOSITION_PENDING,
            "disposition_reason": d["reason"] if appears else None,
            "disposition_updated_at": d["updated_at"] if appears else None,
            # 新进入清单且从未登记处置：标记出来，便于管理员知道要从待排查开始
            "disposition_recorded": appears,
            "is_source": pid in source_ids,
            "lineage": line_of(conn, pid),
        })

    pending = [i["plant_id"] for i in items if i["disposition"] == DISPOSITION_PENDING]
    e["source_plant_ids"] = source_ids
    e["affected_count"] = len(items)
    e["pending_count"] = len(pending)
    e["pending_plant_ids"] = pending
    e["dispositions"] = {
        s: [i["plant_id"] for i in items if i["disposition"] == s]
        for s in DISPOSITIONS
    }
    e["plants"] = items
    return e


def list_events(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id FROM contamination_events ORDER BY id"
    ).fetchall()
    return [event_detail(conn, r["id"]) for r in rows]


def refresh_events(conn) -> list[dict]:
    """谱系更正后按当前谱系刷新每个事件的影响清单。

    影响清单只由当前分株谱系决定；处置记录不删除，只有新进入清单且
    没有处置记录的植株补 pending。
    """
    rows = conn.execute(
        "SELECT id FROM contamination_events ORDER BY id"
    ).fetchall()
    result = []
    for r in rows:
        sync_event_affected(conn, r["id"])  # 新进入清单的植株补 pending 基线
        detail = event_detail(conn, r["id"])
        result.append({
            "event_id": r["id"],
            "affected_count": detail["affected_count"],
            "pending_count": detail["pending_count"],
            "pending_plant_ids": detail["pending_plant_ids"],
        })
    return result


# ---------------------------------------------------------------- 查询

def order_detail(conn, order_id: int) -> dict:
    o = dict(get_or_404(conn, "loan_orders", order_id, "借单"))
    items = conn.execute(
        """
        SELECT li.plant_id, li.returned_at, p.code AS plant_code,
               p.status AS plant_status, p.mother_id
        FROM loan_items li JOIN plants p ON p.id = li.plant_id
        WHERE li.order_id = ? ORDER BY li.plant_id
        """,
        (order_id,),
    ).fetchall()
    o["items"] = [dict(i) for i in items]
    if o["suspend_reason"]:
        o["suspend_reason"] = json.loads(o["suspend_reason"])
    return o


def mother_backup_report(conn, mother_id: int) -> dict:
    """当前可证明的备份数：扣除所有待发、已发占用后的余量（另附纯在架口径）。"""
    committed = occupied_elsewhere(conn)
    operative = mother_margin(conn, mother_id, committed)
    on_shelf = mother_margin(conn, mother_id, set())
    return {
        "operative": operative,
        "on_shelf_only": {
            "available": on_shelf["available"],
            "witnesses": on_shelf["witnesses"],
        },
    }

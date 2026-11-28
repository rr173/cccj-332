"""分株留存服务 HTTP 接口（FastAPI）。

运行：
    uvicorn "app.main:create_app" --factory
    PLANTKEEP_DB=/path/to.db uvicorn "app.main:create_app" --factory
"""
from __future__ import annotations

import os
from typing import Optional

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from . import db, domain, schemas


def create_app(db_path: Optional[str] = None) -> FastAPI:
    db_path = db_path or os.environ.get("PLANTKEEP_DB", "plantkeep.db")
    app = FastAPI(
        title="分株留存服务",
        version="1.0.0",
        description="园艺馆观赏植物分株留存：只管理活体编号与承诺，不涉及基因操作。",
    )
    app.state.db_path = db_path

    conn = db.connect(db_path)
    db.init_db(conn)
    conn.close()

    @app.exception_handler(domain.DomainError)
    async def domain_error_handler(_: Request, exc: domain.DomainError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.message, "info": exc.details},
        )

    def get_conn():
        conn = db.connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    # ---------------------------------------------------------- 基本信息

    @app.get("/", summary="服务信息")
    def index():
        return {
            "service": "分株留存服务",
            "scope": "只管理活体编号与承诺，不涉及基因操作",
            "docs": "/docs",
        }

    # ---------------------------------------------------------- 温室

    @app.post("/greenhouses", status_code=201, summary="登记温室")
    def add_greenhouse(body: schemas.GreenhouseIn, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.create_greenhouse(conn, body.name)

    @app.get("/greenhouses", summary="温室列表")
    def list_greenhouses(conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM greenhouses ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------- 母株

    @app.post("/mothers", status_code=201, summary="登记母株（同时建立母株本体植株）")
    def add_mother(body: schemas.MotherIn, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.create_mother(
                conn, body.code, body.source_group, body.min_backups,
                body.greenhouse_id, body.origin_plant_code,
            )

    @app.get("/mothers", summary="母株列表")
    def list_mothers(conn=Depends(get_conn)):
        rows = conn.execute("SELECT * FROM mothers ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    @app.get("/mothers/{mother_id}", summary="母株详情（含本体植株与备份余量）")
    def mother_detail(mother_id: int, conn=Depends(get_conn)):
        m = domain.get_or_404(conn, "mothers", mother_id, "母株")
        origin = conn.execute(
            "SELECT * FROM plants WHERE mother_id = ? AND is_mother_origin = 1",
            (mother_id,),
        ).fetchone()
        return {
            "mother": dict(m),
            "origin_plant": dict(origin) if origin else None,
            "backups": domain.mother_backup_report(conn, mother_id),
        }

    @app.get("/mothers/{mother_id}/backups",
             summary="当前可证明的备份数与在架见证株")
    def mother_backups(mother_id: int, conn=Depends(get_conn)):
        domain.get_or_404(conn, "mothers", mother_id, "母株")
        return domain.mother_backup_report(conn, mother_id)

    # ---------------------------------------------------------- 来源批与谱系

    @app.post("/batches", status_code=201,
              summary="登记一次分株（一个来源批 + 若干子株，批编号不可重复登记）")
    def add_batch(body: schemas.BatchIn, conn=Depends(get_conn)):
        with db.tx(conn):
            children = [c.model_dump() for c in body.children]
            return domain.register_batch(conn, body.code, body.parent_plant_id, children)

    @app.get("/batches/{batch_id}", summary="来源批详情（含子株与根批）")
    def get_batch(batch_id: int, conn=Depends(get_conn)):
        return domain.batch_detail(conn, batch_id)

    @app.post("/batches/{batch_id}/corrections",
              summary="谱系更正：改来源批亲本（不得成环、不得跨母株串源）")
    def correct_batch(batch_id: int, body: schemas.CorrectionIn, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.correct_lineage(
                conn, batch_id, body.new_parent_plant_id, body.reason
            )

    # ---------------------------------------------------------- 植株

    @app.get("/plants", summary="按母株/温室/状态筛选植株")
    def list_plants(mother_id: Optional[int] = None,
                    greenhouse_id: Optional[int] = None,
                    status: Optional[str] = None,
                    conn=Depends(get_conn)):
        sql = "SELECT * FROM plants WHERE 1=1"
        args: list = []
        if mother_id is not None:
            sql += " AND mother_id = ?"
            args.append(mother_id)
        if greenhouse_id is not None:
            sql += " AND greenhouse_id = ?"
            args.append(greenhouse_id)
        if status is not None:
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY id"
        return [dict(r) for r in conn.execute(sql, args).fetchall()]

    @app.post("/plants/{plant_id}/status",
              summary="在架状态变更（在借植株不得直接改回在架，只能经返架确认）")
    def change_plant_status(plant_id: int, body: schemas.PlantStatusIn,
                            conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.set_plant_status(conn, plant_id, body.status, body.reason)

    # ---------------------------------------------------------- 借单

    @app.post("/loans", status_code=201, summary="策展组申请借单（requested）")
    def add_loan(body: schemas.LoanIn, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.create_loan(
                conn, body.exhibition, body.plant_ids, body.note
            )

    @app.get("/loans", summary="借单列表")
    def list_loans(status: Optional[str] = None, conn=Depends(get_conn)):
        if status:
            rows = conn.execute(
                "SELECT id FROM loan_orders WHERE status = ? ORDER BY id", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT id FROM loan_orders ORDER BY id").fetchall()
        return [domain.order_detail(conn, r["id"]) for r in rows]

    @app.get("/loans/{order_id}", summary="借单详情（含逐株状态与停发原因）")
    def get_loan(order_id: int, conn=Depends(get_conn)):
        return domain.order_detail(conn, order_id)

    @app.post("/loans/{order_id}/approve",
              summary="批准借单：扣掉本单及所有待发、已发株后仍须证明备份名额")
    def approve_loan(order_id: int, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.approve_loan(conn, order_id)

    @app.post("/loans/{order_id}/dispatch",
              summary="发出借单：同一确认中重核余量并逐株确证，整单原子发出")
    def dispatch_loan(order_id: int, conn=Depends(get_conn)):
        with db.tx(conn):
            ok, payload = domain.dispatch_loan(conn, order_id)
        if not ok:
            return JSONResponse(status_code=409, content=payload)
        return payload

    @app.post("/loans/{order_id}/cancel", summary="取消借单（仅未发出可取消）")
    def cancel_loan(order_id: int, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.cancel_loan(conn, order_id)

    @app.post("/loans/{order_id}/returns",
              summary="确认返架：只记录已确认返架的植株，不凭展期结束默认")
    def return_loan(order_id: int, body: schemas.ReturnIn, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.confirm_returns(conn, order_id, body.plant_ids)

    # ---------------------------------------------------------- 污染事件

    @app.post("/contaminations", status_code=201,
              summary="登记污染事件（一个或多个源株，影响范围按分株谱系推导）")
    def add_contamination(body: schemas.ContaminationEventIn, conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.create_contamination_event(
                conn, body.source_plant_ids, body.code, body.note
            )

    @app.get("/contaminations", summary="污染事件列表（含当前影响清单与待排查数）")
    def list_contaminations(conn=Depends(get_conn)):
        return domain.list_events(conn)

    @app.get("/contaminations/{event_id}",
             summary="事件当前影响清单与待排查数量")
    def get_contamination(event_id: int, conn=Depends(get_conn)):
        return domain.event_detail(conn, event_id)

    @app.post("/contaminations/{event_id}/sources",
              summary="为事件追加源株（影响清单按当前谱系扩展）")
    def add_contamination_sources(event_id: int,
                                  body: schemas.ContaminationSourcesIn,
                                  conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.add_event_sources(conn, event_id, body.plant_ids)

    @app.post("/contaminations/{event_id}/dispositions",
              summary="登记影响株处置：待排查 / 已隔离 / 确认安全")
    def set_contamination_disposition(event_id: int,
                                      body: schemas.DispositionIn,
                                      conn=Depends(get_conn)):
        with db.tx(conn):
            return domain.set_disposition(
                conn, event_id, body.plant_id, body.status, body.reason
            )

    # ---------------------------------------------------------- 维护

    @app.post("/admin/reevaluate",
              summary="手动触发未发单重估（状态变更/谱系更正时会自动触发）")
    def reevaluate(conn=Depends(get_conn)):
        with db.tx(conn):
            return {"reevaluation": domain.reevaluate(conn)}

    return app

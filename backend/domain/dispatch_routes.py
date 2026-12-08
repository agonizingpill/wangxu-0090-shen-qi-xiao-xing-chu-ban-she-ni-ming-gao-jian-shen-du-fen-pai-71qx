"""Next-round editorial dispatch compiled from live receipts and dockets."""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain import dispatch

router = APIRouter(tags=["Editorial dispatch"])


@router.post("/dispatch", status_code=201)
def compile_round(body: dispatch.Dispatch, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return dispatch.run_round(conn, body, actor["username"])


@router.get("/dispatch/{code}")
def read_round(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return dispatch.get_round(conn, code)

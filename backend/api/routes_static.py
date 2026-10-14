from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

router = APIRouter()

WEB_DIR = Path(__file__).resolve().parent.parent.parent / "web"


@router.get("/")
async def index(request: Request) -> FileResponse:
    response = FileResponse(WEB_DIR / "index.html")
    response.headers["Cache-Control"] = "no-store"
    return response

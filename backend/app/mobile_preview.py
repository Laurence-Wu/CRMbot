"""Serve a seeded, read-only mobile evaluation build."""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .main import CommandRequest, app as crm_app

DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def crm_endpoint(path: str):
    return next(route.endpoint for route in crm_app.routes if getattr(route, "path", None) == path)


@asynccontextmanager
async def seed(_app: FastAPI):
    await crm_endpoint("/api/sandbox/load")("hypit")
    yield


app = FastAPI(lifespan=seed, docs_url=None, redoc_url=None, openapi_url=None)


class PreviewCommand(BaseModel):
    message: str = Field(pattern=r"^[/／](?:inbox|topics|topic [0-9]{1,6}|search [A-Za-z0-9 -]{1,40})$")


@app.get("/")
async def index():
    return RedirectResponse("/mobile")


@app.get("/mobile")
async def mobile():
    return FileResponse(DIST / "index.html")


@app.get("/healthz")
async def health():
    return {"status": "ok", "dataset": "sandbox", "project": "hypit"}


@app.post("/api/agent/command")
async def run_mobile_command(body: PreviewCommand):
    return await crm_endpoint("/api/agent/command")(CommandRequest(message=body.message, project_slug="hypit"))


app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

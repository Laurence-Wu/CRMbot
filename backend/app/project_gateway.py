from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import secrets
from datetime import timezone
from sqlite3 import IntegrityError, Row
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, AnyHttpUrl, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from .agent_daemon import BeeperAgentDaemon
from .command_catalog import UPDATE_PLATFORMS, normalize_leading_slash
from .db import Database, utcnow_iso
from .engine import SignalEngine
from .projects import infer_link


Platform = Literal["discord", "github", "matrix", "reddit", "slack", "telegram", "webhook", "x"]
ChannelKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")
]
BindingID = Annotated[int, Path(gt=0, le=2**63 - 1)]
_BEARER = HTTPBearer(auto_error=False)
_TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
_MISSING_TOKEN_HASH = hashlib.sha256(b"").hexdigest()
_UPDATE_PLATFORM = "|".join(("all", *UPDATE_PLATFORMS))
_READ_COMMAND = re.compile(
    r"/(?:project|inbox|links|sources|topics(?: (?:active|snoozed|all))?|"
    rf"updates(?: (?:{_UPDATE_PLATFORM}))?|"
    r"(?:prs|issues)(?: (?:[1-9]|1\d|20))?|search [^\r\n]{1,120})",
    re.IGNORECASE,
)
_COMMAND_HELP = "/project · /inbox · /updates [platform] · /links · /sources · /topics [active|snoozed|all] · /prs [1–20] · /issues [1–20] · /search <keyword>"


def _check_link_url(url: AnyHttpUrl) -> AnyHttpUrl:
    infer_link(str(url))
    return url


LinkURL = Annotated[AnyHttpUrl, AfterValidator(_check_link_url)]


class CreateChannelBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    platform: Platform
    channel_key: ChannelKey
    label: str = Field(default="", max_length=120)


class AttachmentLink(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    url: LinkURL
    title: str = Field(default="", max_length=200)
    content_type: str = Field(default="", max_length=100)


class InboundSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    channel_key: ChannelKey
    event_id: Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")]
    text: str = Field(min_length=1, max_length=12000)
    author: str = Field(default="", max_length=200)
    title: str = Field(default="", max_length=250)
    url: LinkURL | None = None
    occurred_at: AwareDatetime | None = None
    attachments: list[AttachmentLink] = Field(default_factory=list, max_length=10)


class InboundCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    channel_key: ChannelKey
    command: str = Field(min_length=1, max_length=150)


def _loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _require_local_owner(request: Request) -> None:
    origin = request.headers.get("origin")
    try:
        origin_url = urlsplit(origin) if origin else None
        origin_is_local = origin_url is None or (
            origin_url.scheme in ("http", "https") and _loopback(origin_url.hostname)
        )
        if request.client and _loopback(request.client.host) and _loopback(request.url.hostname) and origin_is_local:
            return
    except ValueError:
        pass
    raise HTTPException(status_code=403, detail="Manage channel bindings from the local CRMbot session.")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _binding_response(row: Row) -> dict[str, Any]:
    return {key: row[key] for key in ("id", "project_slug", "platform", "channel_key", "label", "created_at")}


def create_project_gateway_router(store: Database, engine: SignalEngine, daemon: BeeperAgentDaemon) -> APIRouter:
    """Expose project-owned connections and a bearer-authenticated adapter endpoint."""
    router = APIRouter()
    owner = [Depends(_require_local_owner)]

    def require_project(slug: str) -> str:
        slug = slug.strip().lower()
        if not store.get_project_group(slug):
            raise HTTPException(status_code=404, detail="Project not found.")
        return slug

    def authenticate_binding(
        binding_id: int,
        credentials: HTTPAuthorizationCredentials | None,
        channel_key: str,
    ) -> dict[str, Any]:
        token = credentials.credentials if credentials else ""
        if _TOKEN_FORMAT.fullmatch(token):
            with store.connect() as conn:
                row = conn.execute("SELECT * FROM project_channel_bindings WHERE id = ?", (binding_id,)).fetchone()
            valid = secrets.compare_digest(_hash_token(token), row["token_hash"] if row else _MISSING_TOKEN_HASH)
            if row and valid:
                if row["channel_key"] != channel_key:
                    raise HTTPException(status_code=403, detail="The token is bound to a different channel.")
                return _binding_response(row)
        raise HTTPException(
            status_code=401, detail="Invalid channel bearer token.", headers={"WWW-Authenticate": "Bearer"}
        )

    @router.get("/api/projects/{slug}/channels", dependencies=owner)
    async def list_channel_bindings(slug: str) -> dict[str, Any]:
        slug = require_project(slug)
        with store.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_channel_bindings WHERE project_slug = ? ORDER BY id", (slug,)
            ).fetchall()
        return {"project_slug": slug, "bot_id": slug, "channels": [_binding_response(row) for row in rows]}

    @router.post("/api/projects/{slug}/channels", dependencies=owner, status_code=201)
    async def create_channel_binding(slug: str, body: CreateChannelBinding, response: Response) -> dict[str, Any]:
        slug = require_project(slug)
        token = secrets.token_urlsafe(32)
        created_at = utcnow_iso()
        try:
            with store.connect() as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO project_channel_bindings(project_slug, platform, channel_key, label, token_hash, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (slug, body.platform, body.channel_key, body.label, _hash_token(token), created_at),
                )
                binding_id = cursor.lastrowid
        except IntegrityError as exc:
            raise HTTPException(status_code=409, detail="This project already has that channel binding.") from exc
        response.headers["Cache-Control"] = "no-store"
        return {
            "id": binding_id,
            "project_slug": slug,
            "bot_id": slug,
            "platform": body.platform,
            "channel_key": body.channel_key,
            "label": body.label,
            "created_at": created_at,
            "token": token,
        }

    @router.delete("/api/projects/{slug}/channels/{binding_id}", dependencies=owner, status_code=204)
    async def delete_channel_binding(slug: str, binding_id: BindingID) -> Response:
        slug = require_project(slug)
        with store.connect() as conn:
            removed = conn.execute(
                "DELETE FROM project_channel_bindings WHERE id = ? AND project_slug = ?", (binding_id, slug)
            ).rowcount
            if not removed:
                raise HTTPException(status_code=404, detail="Channel binding not found.")
        return Response(status_code=204)

    @router.post("/api/project-channels/{binding_id}/signals")
    async def receive_signal(
        binding_id: BindingID,
        body: InboundSignal,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)],
    ) -> dict[str, Any]:
        binding = authenticate_binding(binding_id, credentials, body.channel_key)
        project = binding["project_slug"]
        event_key = json.dumps([binding["channel_key"], body.event_id], ensure_ascii=False, separators=(",", ":"))
        author = body.author or "unknown"
        author_key = json.dumps(
            [project, binding["platform"], binding["channel_key"], author], ensure_ascii=False, separators=(",", ":")
        )
        item = {
            "source_type": binding["platform"],
            "external_id": f"gateway:{event_key}",
            "channel_name": binding["label"] or binding["channel_key"],
            "title": body.title or " ".join(body.text.split())[:72],
            "content": body.text,
            "author_handle": f"gateway:{author_key}",
            "author_display": author,
            "url": str(body.url) if body.url else "",
            "created_at": (
                body.occurred_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                if body.occurred_at else utcnow_iso()
            ),
            "metadata": {
                "via": "project_gateway",
                "binding_id": binding_id,
                "channel_key": binding["channel_key"],
                "external_event_id": body.event_id,
                "attachments": [attachment.model_dump(mode="json") for attachment in body.attachments],
            },
        }
        outcome = await engine.ingest_message(item, project_slug=project)
        if outcome.get("inserted"):
            daemon.command_room.invalidate_context_cache(project)
        return {"project_slug": project, "bot_id": project, "platform": binding["platform"], **outcome}

    @router.post("/api/project-channels/{binding_id}/commands")
    async def receive_command(
        binding_id: BindingID,
        body: InboundCommand,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER)],
    ) -> dict[str, Any]:
        binding = authenticate_binding(binding_id, credentials, body.channel_key)
        project = binding["project_slug"]
        command = normalize_leading_slash(body.command)
        if command.lower() == "/help":
            reply = _COMMAND_HELP
        elif _READ_COMMAND.fullmatch(command):
            reply = await daemon.execute_chat_command(command, project_slug=project)
        else:
            raise HTTPException(status_code=400, detail=f"Available read-only commands: {_COMMAND_HELP}")
        return {"project_slug": project, "bot_id": project, "platform": binding["platform"], "reply": reply}

    return router

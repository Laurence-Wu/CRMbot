from __future__ import annotations

import asyncio
import json
from collections import Counter
from unittest.mock import AsyncMock

import httpx
import pytest

from test_api import _make_agent_daemon


REPO = "example/desktop"
PR = {"number": 11, "title": "Add composer support", "body": "Original text", "user": {"login": "contributor"}}
ISSUE = {"number": 17, "title": "Composer feedback", "body": "Original issue"}
REPO_ENRICHMENT = Counter({"pr-detail": 1, "pr-files": 1, "author-history": 1})
USER_ENRICHMENT = Counter({"pr-detail": 1, "pr-files": 1})


class FakeGitHub:
    def __init__(self):
        self.calls = Counter()
        self.prs = [PR]
        self.issues = [ISSUE]
        self.repos = [{"name": "desktop", "full_name": REPO, "stargazers_count": 42}]
        self.responses: dict[str, httpx.Response] = {}

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        path = request.url.path
        if path in self.responses:
            return self.responses[path]
        prefix = f"/repos/{REPO}"
        if path == f"{prefix}/pulls":
            self.calls["pull-list"] += 1
            return httpx.Response(200, json=self.prs)
        if path == f"{prefix}/issues":
            self.calls["issue-list"] += 1
            return httpx.Response(200, json=self.issues)
        if path == "/users/example/repos":
            self.calls["overview"] += 1
            return httpx.Response(200, json=self.repos)
        if path == "/search/issues":
            if request.url.params["q"].startswith("repo:"):
                self.calls["author-history"] += 1
                return httpx.Response(200, json={"total_count": 3})
            self.calls["user-list"] += 1
            repo_url = f"https://api.github.com{prefix}"
            items = [{**pr, "pull_request": {}, "repository_url": repo_url} for pr in self.prs]
            items.extend({**issue, "repository_url": repo_url} for issue in self.issues)
            return httpx.Response(200, json={"total_count": len(items), "items": items})
        if path.startswith(f"{prefix}/pulls/"):
            if path.endswith("/files"):
                self.calls["pr-files"] += 1
                return httpx.Response(200, json=[{"filename": "test_composer.py"}])
            self.calls["pr-detail"] += 1
            return httpx.Response(200, json={"additions": 31, "deletions": 9, "changed_files": 1})
        raise AssertionError(f"Unexpected test request: {path}")


def _install_fake_github(monkeypatch, engine, provider):
    monkeypatch.setattr(engine.github, "_headers", lambda: {})
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(provider.respond), **kwargs),
    )


@pytest.mark.parametrize(
    "source_type, identifier, listings, enrichment",
    [
        ("github_repo", REPO, Counter({"pull-list": 1, "issue-list": 1}), REPO_ENRICHMENT),
        ("github_user", "example", Counter({"user-list": 1}), USER_ENRICHMENT),
    ],
)
def test_sync_reuses_enrichment_only_for_existing_prs_in_the_selected_project(
    tmp_path, monkeypatch, source_type, identifier, listings, enrichment,
):
    daemon = _make_agent_daemon(tmp_path)
    engine = daemon.engine
    for project in ("left", "right"):
        daemon.db.create_project_group(slug=project, name=project, activate=False)
        daemon.db.upsert_monitored_source(project, source_type, identifier, identifier)

    triage = AsyncMock(return_value={"pool": "noise", "reason": "Fixture", "method": "rules", "is_borderline": False})
    monkeypatch.setattr(engine, "triage_message", triage)
    provider = FakeGitHub()
    _install_fake_github(monkeypatch, engine, provider)

    async def sync(project):
        provider.calls.clear()
        summary = await engine.sync_monitored_sources(project_slug=project, push_github_feed=False)
        assert not summary["errors"]
        return summary["inserted"], summary["synced_sources"][0]["fetched"]

    async def run():
        assert await sync("left") == (2, 2)
        overview = Counter({"overview": 1}) if source_type == "github_user" else Counter()
        assert provider.calls == listings + enrichment + overview
        assert await sync("left") == (0, 2)
        assert provider.calls == listings

        assert await sync("right") == (2, 2)
        assert provider.calls == listings + enrichment

        provider.prs = [{**PR, "title": "Revised composer support", "labels": [{"name": "ready"}]}]
        provider.issues = []
        if source_type == "github_repo":
            observed = await engine.github.fetch_repo_signals(REPO, project_slug="left")
        else:
            bundle = await engine.github.fetch_user_all_repos_signals("example", project_slug="left")
            assert bundle["total_open_matches"] == 1
            observed = bundle["items"]
        assert len(observed) == 1 and "Revised composer support" in observed[0]["title"]
        assert observed[0]["metadata"]["labels"] == ["ready"]
        assert observed[0]["metadata"]["additions"] == 31

        provider.prs.append({**PR, "number": ISSUE["number"]})
        assert await sync("left") == (1, 2)
        assert provider.calls == listings + enrichment
        assert triage.await_count == 5

        daemon.db.clear_project_history("left")
        assert await sync("left") == (2, 2)
        assert provider.calls == listings + enrichment + enrichment

    asyncio.run(run())


@pytest.mark.parametrize(
    "path, status, payload, error",
    [
        ("/users/example/repos", 403, {"message": "Rate limit"}, "repository overview failed (HTTP 403)"),
        ("/search/issues", 429, {"message": "Rate limit"}, "issue and PR search failed (HTTP 429)"),
        ("/users/example/repos", 200, {}, "repository overview returned an invalid repository list"),
        ("/search/issues", 200, {}, "issue and PR search returned invalid results"),
    ],
)
def test_failed_github_user_sync_keeps_the_last_successful_snapshot(tmp_path, monkeypatch, path, status, payload, error):
    daemon = _make_agent_daemon(tmp_path)
    engine = daemon.engine
    daemon.db.create_project_group(slug="example", name="Example", activate=False)
    source = daemon.db.upsert_monitored_source("example", "github_user", "example", "Example GitHub")
    provider = FakeGitHub()
    provider.prs = []
    triage = AsyncMock(return_value={"pool": "noise", "reason": "Fixture", "method": "rules", "is_borderline": False})
    monkeypatch.setattr(engine, "triage_message", triage)
    _install_fake_github(monkeypatch, engine, provider)

    def snapshot():
        with daemon.db.connect() as conn:
            row = conn.execute(
                "SELECT last_synced_at, metadata_json FROM monitored_sources WHERE id = ?", (source["id"],),
            ).fetchone()
        return row["last_synced_at"], json.loads(row["metadata_json"])

    async def sync(timestamp):
        monkeypatch.setattr("app.engine.utcnow_iso", lambda: timestamp)
        engine.github.clear_cache()
        return await engine.sync_monitored_sources(project_slug="example", push_github_feed=False)

    async def run():
        first_time = "2026-06-12T10:00:00Z"
        first = await sync(first_time)
        assert not first["errors"] and first["inserted"] == 1
        last_success = snapshot()
        assert last_success[0] == first_time
        assert last_success[1]["total_repos"] == 1
        assert last_success[1]["total_stars"] == 42
        assert last_success[1]["total_open_matches"] == 1

        provider.repos = []
        provider.issues = []
        provider.responses[path] = httpx.Response(status, json=payload)
        failed = await sync("2026-06-12T10:03:00Z")
        assert not failed["synced_sources"] and failed["inserted"] == 0
        assert len(failed["errors"]) == 1
        assert failed["errors"][0] == {
            "project_slug": "example", "source_type": "github_user", "source": "example", "error": f"GitHub {error}.",
        }
        assert snapshot() == last_success

        provider.responses.clear()
        empty_time = "2026-06-12T10:06:00Z"
        empty = await sync(empty_time)
        assert not empty["errors"] and empty["synced_sources"][0]["fetched"] == 0
        synced_at, metadata = snapshot()
        assert synced_at == empty_time
        assert metadata["total_repos"] == metadata["total_stars"] == metadata["total_open_matches"] == 0
        assert metadata["top_repos"] == []

    asyncio.run(run())

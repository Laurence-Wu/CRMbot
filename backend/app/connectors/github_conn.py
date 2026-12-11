from __future__ import annotations

import json
import subprocess
import time
from typing import Any

import httpx

from ..db import Database

AI_SLOP_PHRASES = (
    "as an ai language model",
    "this pull request aims to improve",
    "in summary, these changes enhance",
    "comprehensive enhancement",
    "fix typo in readme",
)


class GitHubConnector:
    """GitHub PR & Issue connector using local `gh` CLI credentials or GITHUB_TOKEN."""

    def __init__(self, database: Database):
        self.db = database
        self._cached_gh_token: str | None = None
        self._overview_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def clear_cache(self) -> None:
        self._overview_cache.clear()

    def get_token(self) -> str:
        setting_token = self.db.get_setting("github_token", "").strip()
        if setting_token:
            return setting_token
        if self._cached_gh_token is None:
            try:
                out = subprocess.check_output(["gh", "auth", "token"], stderr=subprocess.DEVNULL, timeout=4)
                self._cached_gh_token = out.decode().strip()
            except Exception:
                self._cached_gh_token = ""
        return self._cached_gh_token

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "SignalFirstBot/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        tok = self.get_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    async def get_status(self) -> dict[str, Any]:
        tok = self.get_token()
        if not tok:
            return {"authenticated": False, "login": "", "source": "none"}
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r = await client.get("https://api.github.com/user", headers=self._headers())
            if r.status_code == 200:
                return {"authenticated": True, "login": r.json().get("login", ""), "source": "gh_cli_or_token"}
        except Exception:
            pass
        return {"authenticated": bool(tok), "login": "", "source": "token_present"}

    async def discover_repos(self, query: str = "hypit") -> list[dict[str, Any]]:
        """Discover hypit-ai/hypit and related ecosystem repos/skills on GitHub."""
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        async with httpx.AsyncClient(timeout=12.0) as client:
            for q in (query, f"{query} svml", f"{query} skill"):
                try:
                    resp = await client.get(
                        "https://api.github.com/search/repositories",
                        headers=self._headers(),
                        params={"q": q, "sort": "stars", "order": "desc", "per_page": 10},
                    )
                    if resp.status_code != 200:
                        continue
                    for item in resp.json().get("items", []):
                        full = item.get("full_name", "")
                        if not full or full in seen:
                            continue
                        seen.add(full)
                        results.append(
                            {
                                "source_type": "github_repo",
                                "identifier": full,
                                "display_name": full,
                                "description": item.get("description") or "GitHub repository",
                                "url": item.get("html_url", ""),
                                "stars": item.get("stargazers_count", 0),
                                "open_issues": item.get("open_issues_count", 0),
                                "language": item.get("language") or "",
                                "updated_at": item.get("updated_at", ""),
                            }
                        )
                except Exception:
                    continue
        results.sort(key=lambda r: (r["identifier"] != "hypit-ai/hypit", -r["stars"]))
        return results[:15]

    def _stored_pr_metadata(self, project_slug: str | None, external_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Reuse enrichment only for PRs ingestion will deduplicate within this project."""
        if not project_slug or not external_ids:
            return {}
        placeholders = ", ".join("?" for _ in external_ids)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"""SELECT external_id, metadata_json FROM raw_messages
                    WHERE project_slug = ? AND source_type = 'github_pr' AND is_sandbox = 0
                    AND external_id IN ({placeholders}) AND json_valid(metadata_json)""",
                (project_slug, *external_ids),
            ).fetchall()
        stored: dict[str, dict[str, Any]] = {}
        for row in rows:
            metadata = json.loads(row["metadata_json"])
            if (
                isinstance(metadata, dict)
                and all(isinstance(metadata.get(key), int) for key in ("additions", "deletions", "changed_files"))
                and isinstance(metadata.get("filenames"), list)
            ):
                stored[row["external_id"]] = metadata
        return stored

    async def fetch_repo_signals(
        self, repo: str, limit_prs: int = 8, limit_issues: int = 10, *, project_slug: str | None = None
    ) -> list[dict[str, Any]]:
        """Pull open PRs (with diff fingerprint & author history) and open Issues."""
        items: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=15.0) as client:
            pr_resp = await client.get(
                f"https://api.github.com/repos/{repo}/pulls",
                headers=self._headers(),
                params={"state": "open", "per_page": limit_prs, "sort": "updated", "direction": "desc"},
            )
            if pr_resp.status_code == 200:
                prs = pr_resp.json()[:limit_prs]
                stored = self._stored_pr_metadata(project_slug, [f"{repo}#pr-{pr['number']}" for pr in prs])
                for pr in prs:
                    num = pr["number"]
                    external_id = f"{repo}#pr-{num}"
                    author = (pr.get("user") or {}).get("login", "unknown")
                    enrichment = stored.get(external_id)
                    if enrichment is None:
                        enrichment = await self._fetch_repo_pr_enrichment(client, repo, pr, author)
                    body_text = (pr.get("body") or "").strip()
                    lower_all = f"{pr.get('title', '')} {body_text}".lower()
                    additions = enrichment.get("additions", 0)
                    deletions = enrichment.get("deletions", 0)
                    docs_only = enrichment.get("docs_only", False)
                    has_tests = enrichment.get("has_tests", False)
                    suspected_ai_slop = any(p in lower_all for p in AI_SLOP_PHRASES) or (
                        docs_only and additions + deletions <= 8 and not has_tests
                    )
                    items.append(
                        {
                            "source_type": "github_pr",
                            "external_id": external_id,
                            "channel_name": f"{repo} (PR)",
                            "url": pr.get("html_url", ""),
                            "author_handle": author,
                            "author_display": author,
                            "title": f"PR #{num}: {pr.get('title', '')}",
                            "content": f"{pr.get('title', '')}\n\n{body_text[:1500]}".strip(),
                            "created_at": pr.get("created_at", ""),
                            "metadata": {
                                "repo": repo,
                                "pr_number": num,
                                "additions": additions,
                                "deletions": deletions,
                                "changed_files": enrichment.get("changed_files", 0),
                                "filenames": enrichment.get("filenames", []),
                                "docs_only": docs_only,
                                "has_tests": has_tests,
                                "suspected_ai_slop": suspected_ai_slop,
                                "author_prior_merged_prs": enrichment.get("author_prior_merged_prs", 0),
                                "labels": [lb.get("name", "") for lb in pr.get("labels", [])],
                            },
                        }
                    )

            iss_resp = await client.get(
                f"https://api.github.com/repos/{repo}/issues",
                headers=self._headers(),
                params={"state": "open", "per_page": limit_issues + 8, "sort": "updated", "direction": "desc"},
            )
            if pr_resp.status_code != 200 and iss_resp.status_code != 200:
                raise RuntimeError(f"GitHub 无法读取此仓库（HTTP {pr_resp.status_code}/{iss_resp.status_code}）。")
            if iss_resp.status_code == 200:
                count = 0
                for iss in iss_resp.json():
                    if "pull_request" in iss:
                        continue
                    count += 1
                    if count > limit_issues:
                        break
                    num = iss["number"]
                    author = (iss.get("user") or {}).get("login", "unknown")
                    body_text = (iss.get("body") or "").strip()
                    items.append(
                        {
                            "source_type": "github_issue",
                            "external_id": f"{repo}#issue-{num}",
                            "channel_name": f"{repo} (Issue)",
                            "url": iss.get("html_url", ""),
                            "author_handle": author,
                            "author_display": author,
                            "title": f"Issue #{num}: {iss.get('title', '')}",
                            "content": f"{iss.get('title', '')}\n\n{body_text[:1500]}".strip(),
                            "created_at": iss.get("created_at", ""),
                            "metadata": {
                                "repo": repo,
                                "issue_number": num,
                                "comments": iss.get("comments", 0),
                                "labels": [lb.get("name", "") for lb in iss.get("labels", [])],
                            },
                        }
                    )
        return items

    async def _fetch_repo_pr_enrichment(
        self, client: httpx.AsyncClient, repo: str, pr: dict[str, Any], author: str
    ) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{repo}/pulls/{pr['number']}"
        detail_resp = await client.get(url, headers=self._headers())
        detail = detail_resp.json() if detail_resp.status_code == 200 else pr
        files_resp = await client.get(f"{url}/files", headers=self._headers(), params={"per_page": 30})
        files = files_resp.json() if files_resp.status_code == 200 else []
        filenames = [file.get("filename", "") for file in files] if isinstance(files, list) else []
        docs_only = bool(filenames) and all(
            fn.lower().endswith((".md", ".mdx", ".txt")) or "docs/" in fn.lower() for fn in filenames
        )
        has_tests = any("test" in fn.lower() or "spec" in fn.lower() or "__tests__" in fn.lower() for fn in filenames)
        prior_merged = 0
        try:
            history = await client.get(
                "https://api.github.com/search/issues",
                headers=self._headers(),
                params={"q": f"repo:{repo} is:pr is:merged author:{author}", "per_page": 1},
            )
            if history.status_code == 200:
                prior_merged = int(history.json().get("total_count", 0))
        except Exception:
            pass
        return {
            "additions": int(detail.get("additions", 0)),
            "deletions": int(detail.get("deletions", 0)),
            "changed_files": int(detail.get("changed_files", len(filenames))),
            "filenames": filenames[:12],
            "docs_only": docs_only,
            "has_tests": has_tests,
            "author_prior_merged_prs": prior_merged,
        }

    @staticmethod
    def _user_listing_payload(response: httpx.Response, operation: str) -> Any:
        if response.status_code != 200:
            raise RuntimeError(f"GitHub {operation} failed (HTTP {response.status_code}).")
        try:
            return response.json()
        except ValueError as exc:
            raise ValueError(f"GitHub {operation} returned invalid JSON.") from exc

    async def fetch_user_repos_overview(self, username: str, limit: int = 100, *, bypass_cache: bool = False) -> dict[str, Any]:
        """Fetch all public repositories owned by a GitHub user (sorted by most recently updated)."""
        clean_user = username.strip().lstrip("@")
        cache_key = f"{clean_user.lower()}:{limit}"
        now = time.monotonic()
        if not bypass_cache and cache_key in self._overview_cache:
            ts, cached = self._overview_cache[cache_key]
            if now - ts < 120.0:
                return cached
        repos_out: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"https://api.github.com/users/{clean_user}/repos",
                headers=self._headers(),
                params={"per_page": min(limit, 100), "sort": "updated", "direction": "desc", "type": "owner"},
            )
        repos = self._user_listing_payload(resp, "repository overview")
        if not isinstance(repos, list) or any(not isinstance(repo, dict) for repo in repos):
            raise ValueError("GitHub repository overview returned an invalid repository list.")
        for r in repos:
            repos_out.append(
                {
                    "full_name": r.get("full_name", ""),
                    "name": r.get("name", ""),
                    "description": r.get("description") or "",
                    "stars": int(r.get("stargazers_count", 0) or 0),
                    "forks": int(r.get("forks_count", 0) or 0),
                    "open_issues": int(r.get("open_issues_count", 0) or 0),
                    "language": r.get("language") or "",
                    "fork": bool(r.get("fork", False)),
                    "archived": bool(r.get("archived", False)),
                    "pushed_at": r.get("pushed_at") or r.get("updated_at") or "",
                    "html_url": r.get("html_url", ""),
                }
            )
        non_forks = [r for r in repos_out if not r["fork"]]
        total_stars = sum(r["stars"] for r in repos_out)
        open_issues_sum = sum(r["open_issues"] for r in repos_out)
        repos_by_stars = sorted(non_forks or repos_out, key=lambda x: (-x["stars"], x["pushed_at"]))
        result = {
            "username": clean_user,
            "total_repos": len(repos_out),
            "non_fork_repos": len(non_forks),
            "total_stars": total_stars,
            "open_issues_sum": open_issues_sum,
            "repos": repos_out,
            "top_repos": repos_by_stars[:15],
        }
        self._overview_cache[cache_key] = (time.monotonic(), result)
        return result

    async def fetch_user_all_repos_signals(
        self, username: str, *, limit: int = 25, enrich_prs: int = 6, project_slug: str | None = None
    ) -> dict[str, Any]:
        """Monitor ALL repositories of a GitHub user in a rate-limit-friendly way via Search API + PR diff enrichment."""
        clean_user = username.strip().lstrip("@")
        overview = await self.fetch_user_repos_overview(clean_user)
        items: list[dict[str, Any]] = []
        enriched_pr_count = 0

        async with httpx.AsyncClient(timeout=18.0) as client:
            resp = await client.get(
                "https://api.github.com/search/issues",
                headers=self._headers(),
                params={
                    "q": f"user:{clean_user} is:open",
                    "sort": "updated",
                    "order": "desc",
                    "per_page": min(limit, 50),
                },
            )
            payload = self._user_listing_payload(resp, "issue and PR search")
            if (
                not isinstance(payload, dict)
                or type(payload.get("total_count")) is not int
                or payload["total_count"] < 0
                or not isinstance(payload.get("items"), list)
                or any(not isinstance(item, dict) for item in payload["items"])
            ):
                raise ValueError("GitHub issue and PR search returned invalid results.")
            total_open_matches = payload["total_count"]
            records = []
            for raw in payload["items"]:
                repo_url = str(raw.get("repository_url") or "")
                repo = (
                    repo_url.split("/repos/", 1)[1].strip("/")
                    if "/repos/" in repo_url
                    else f"{clean_user}/unknown"
                )
                num = int(raw.get("number") or 0)
                records.append((repo, num, raw))
            stored = self._stored_pr_metadata(
                project_slug, [f"{repo}#pr-{num}" for repo, num, raw in records if "pull_request" in raw],
            )

            for repo, num, raw in records:
                author = (raw.get("user") or {}).get("login", "unknown")
                title_text = raw.get("title") or ""
                body_text = (raw.get("body") or "").strip()
                is_pr = "pull_request" in raw
                labels = [lb.get("name", "") for lb in (raw.get("labels") or []) if isinstance(lb, dict)]

                if is_pr:
                    external_id = f"{repo}#pr-{num}"
                    saved = stored.get(external_id, {})
                    additions = saved.get("additions", 0)
                    deletions = saved.get("deletions", 0)
                    changed_files = saved.get("changed_files", 0)
                    filenames: list[str] = saved.get("filenames", [])
                    docs_only = saved.get("docs_only", False)
                    has_tests = saved.get("has_tests", False)
                    should_enrich = enriched_pr_count < enrich_prs and num > 0
                    if should_enrich:
                        enriched_pr_count += 1
                    if should_enrich and external_id not in stored:
                        try:
                            d_resp = await client.get(
                                f"https://api.github.com/repos/{repo}/pulls/{num}",
                                headers=self._headers(),
                            )
                            detail = d_resp.json() if d_resp.status_code == 200 else {}
                            f_resp = await client.get(
                                f"https://api.github.com/repos/{repo}/pulls/{num}/files",
                                headers=self._headers(),
                                params={"per_page": 25},
                            )
                            files = (
                                f_resp.json()
                                if f_resp.status_code == 200 and isinstance(f_resp.json(), list)
                                else []
                            )
                            filenames = [f.get("filename", "") for f in files]
                            additions = int(detail.get("additions", 0) or 0)
                            deletions = int(detail.get("deletions", 0) or 0)
                            changed_files = int(detail.get("changed_files", len(filenames)) or len(filenames))
                            docs_only = bool(filenames) and all(
                                fn.lower().endswith((".md", ".mdx", ".txt")) or "docs/" in fn.lower()
                                for fn in filenames
                            )
                            has_tests = any(
                                "test" in fn.lower() or "spec" in fn.lower() or "__tests__" in fn.lower()
                                for fn in filenames
                            )
                        except Exception:
                            pass
                    lower_all = f"{title_text} {body_text}".lower()
                    suspected_ai_slop = any(p in lower_all for p in AI_SLOP_PHRASES) or (
                        docs_only and additions + deletions <= 8 and not has_tests
                    )
                    items.append(
                        {
                            "source_type": "github_pr",
                            "external_id": external_id,
                            "channel_name": f"{repo} (PR)",
                            "url": raw.get("html_url", ""),
                            "author_handle": author,
                            "author_display": author,
                            "title": f"[{repo.split('/')[-1]}] PR #{num}: {title_text}",
                            "content": f"{title_text}\n\n{body_text[:1500]}".strip(),
                            "created_at": raw.get("created_at", ""),
                            "metadata": {
                                "repo": repo,
                                "owner": clean_user,
                                "pr_number": num,
                                "additions": additions,
                                "deletions": deletions,
                                "changed_files": changed_files,
                                "filenames": filenames[:12],
                                "docs_only": docs_only,
                                "has_tests": has_tests,
                                "suspected_ai_slop": suspected_ai_slop,
                                "labels": labels,
                            },
                        }
                    )
                else:
                    items.append(
                        {
                            "source_type": "github_issue",
                            "external_id": f"{repo}#issue-{num}",
                            "channel_name": f"{repo} (Issue)",
                            "url": raw.get("html_url", ""),
                            "author_handle": author,
                            "author_display": author,
                            "title": f"[{repo.split('/')[-1]}] Issue #{num}: {title_text}",
                            "content": f"{title_text}\n\n{body_text[:1500]}".strip(),
                            "created_at": raw.get("created_at", ""),
                            "metadata": {
                                "repo": repo,
                                "owner": clean_user,
                                "issue_number": num,
                                "comments": raw.get("comments", 0),
                                "labels": labels,
                            },
                        }
                    )

        return {"items": items, "overview": overview, "total_open_matches": total_open_matches}

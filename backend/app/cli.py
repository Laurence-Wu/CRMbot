from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import AsyncGenerator, Iterable
from time import monotonic
from typing import Any

import httpx
from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app_or_none
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.filters import Condition, has_completions, has_focus
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.spinner import Spinner
from rich.text import Text

from .command_catalog import QUICK_COMMANDS, SLASH_COMMANDS, VISIBLE_COMMANDS, normalize_leading_slash


LOCAL_CLI_COMMANDS: dict[str, str] = {
    "use": "切换当前终端中的项目",
    "quit": "退出 CRMbot 终端",
}


class CRMBotCompleter(Completer):
    """Complete commands locally and request contextual options on demand."""

    def __init__(
        self,
        base_url: str,
        get_active_slug,
        *,
        bots_cache: list[dict[str, Any]] | None = None,
        repos_cache: dict[str, list[str]] | None = None,
        catalog: list[dict[str, Any]] | None = None,
        remote_fetch: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.get_active_slug = get_active_slug
        self.bots_cache = bots_cache or []
        self.repos_cache = repos_cache or {}
        self.remote_fetch = remote_fetch
        self.catalog = {
            name: {**SLASH_COMMANDS[name], "insert": f"/{name}", "display": f"/{SLASH_COMMANDS[name]['usage']}"}
            for name in VISIBLE_COMMANDS
        }
        for item in catalog or []:
            insert = item.get("insert")
            if isinstance(insert, str) and re.fullmatch(r"/[a-z0-9_-]+", insert):
                self.catalog[insert[1:]] = item
        for name, desc in LOCAL_CLI_COMMANDS.items():
            self.catalog[name] = {
                "insert": f"/{name}", "display": "/use <项目名>" if name == "use" else f"/{name}",
                "desc": desc, "submenu": name == "use",
            }
        self._argument_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}

    @staticmethod
    def _prefix(document: Document) -> str:
        before = document.text_before_cursor
        after = document.text_after_cursor
        if (after and not after[0].isspace()) or "\n" in before:
            return ""
        prefix = normalize_leading_slash(before.lstrip())
        return prefix if re.match(r"^/[a-zA-Z0-9_-]*(?: |$)", prefix) else ""

    @staticmethod
    def _insert_text(item: dict[str, Any]) -> str:
        return re.split(r"\s+[<\[]", str(item.get("insert") or ""), maxsplit=1)[0]

    @staticmethod
    def _entry(item: dict[str, Any], text: str, prefix: str, document: Document) -> Completion:
        insert = str(item["insert"])
        display = str(item.get("display") or text)
        marker = {"model": "模型", "sync": "同步"}.get(item.get("latency"), "")
        desc = str(item.get("desc") or "")
        needs_more = item.get("submenu") or insert != text or " <" in display
        return Completion(
            text + (" " if needs_more and not document.text_after_cursor else ""),
            start_position=-len(prefix),
            display=display,
            display_meta=" · ".join(filter(None, (desc, marker))),
        )

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        prefix = self._prefix(document)
        if not prefix:
            return
        command, separator, typed_argument = prefix[1:].partition(" ")
        command, argument = command.lower(), typed_argument.lower()
        if not separator or not prefix[1:].strip():
            if not command:
                matches = QUICK_COMMANDS
            else:
                matches = sorted(
                    (name for name in self.catalog if command in name),
                    key=lambda name: (name != command, not name.startswith(command), name),
                )
            for name in matches:
                item = self.catalog[name]
                yield self._entry(item, self._insert_text(item), prefix, document)
            return
        if " " in argument:
            return
        if command in ("use", "bot", "group"):
            for bot in self.bots_cache:
                slug = str(bot.get("slug") or "")
                if slug and slug.startswith(argument):
                    yield Completion(slug, start_position=-len(typed_argument), display_meta=str(bot.get("name") or ""))
        elif command == "repos":
            for repo in self.repos_cache.get(self.get_active_slug(), []):
                if argument in repo.lower():
                    yield Completion(repo, start_position=-len(typed_argument), display_meta="监控中的仓库")

    async def get_completions_async(
        self, document: Document, complete_event: CompleteEvent,
    ) -> AsyncGenerator[Completion, None]:
        for completion in self.get_completions(document, complete_event):
            yield completion
        prefix = self._prefix(document)
        command, separator, argument = prefix[1:].lower().partition(" ")
        if (not self.remote_fetch or not separator or command in ("use", "bot", "group", "repos")
                or not self.catalog.get(command, {}).get("submenu")):
            return
        if len(prefix) > 64 or not re.fullmatch(r"(?:[a-z0-9_@./#-]+ ?){0,2}", argument, re.ASCII):
            return
        if command == "matrix" and argument.startswith("bind "):
            return
        if command in ("draft", "topic", "snooze") and " " in argument:
            return
        app = get_app_or_none()
        if complete_event.text_inserted:
            await asyncio.sleep(0.12)
            if app is not None and app.is_running and app.current_buffer.document != document:
                return
        items = await self._arguments(prefix, self.get_active_slug())
        seen: set[str] = set()
        for item in items:
            content = self._insert_text(item)
            if (not content.lower().startswith(prefix.lower()) or len(content) > 160
                    or "\n" in content or "\r" in content or content.lower() in seen):
                continue
            seen.add(content.lower())
            yield self._entry(item, content, prefix, document)

    async def _arguments(self, prefix: str, slug: str) -> list[dict[str, Any]]:
        key = (slug, prefix.lower())
        now = monotonic()
        cached = self._argument_cache.get(key)
        if cached and now < cached[0]:
            return cached[1]
        try:
            async with httpx.AsyncClient(timeout=0.6, trust_env=False) as client:
                response = await client.get(
                    f"{self.base_url}/api/agent/completions", params={"prefix": prefix, "project_slug": slug},
                )
                response.raise_for_status()
                items = response.json().get("items") or []
        except (httpx.HTTPError, ValueError):
            return []
        if len(self._argument_cache) >= 64:
            self._argument_cache.clear()
        self._argument_cache[key] = (monotonic() + 10, items)
        return items


async def _load_initial_metadata(
    base_url: str, initial_bot: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[str]], list[dict[str, Any]]]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(1.0, connect=0.35), trust_env=False) as client:
        async def fetch(path: str, **params: str) -> Any:
            try:
                response = await client.get(f"{base_url}{path}", params=params)
                response.raise_for_status()
                return response.json()
            except (httpx.HTTPError, ValueError):
                return None

        groups, sources, catalog = await asyncio.gather(
            fetch("/api/groups"), fetch("/api/sources", **({"project_slug": initial_bot} if initial_bot else {})),
            fetch("/api/agent/completions", prefix="/", catalog="true"),
        )
    repos: dict[str, dict[str, str]] = {}
    for source in sources or []:
        slug = source.get("project_slug")
        if not slug or not source.get("enabled", True):
            continue
        identifier = source.get("identifier") or ""
        source_type = source.get("source_type")
        if source_type == "github_repo":
            candidates = [identifier]
        elif source_type == "github_user":
            candidates = [
                repo.get("full_name") or f"{identifier}/{repo.get('name', '')}"
                for repo in (source.get("metadata") or {}).get("top_repos") or []
                if isinstance(repo, dict)
            ]
        else:
            continue
        for name in candidates:
            if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", name):
                repos.setdefault(slug, {}).setdefault(name.lower(), name)
    return (groups or {}).get("groups", []), {slug: list(names.values()) for slug, names in repos.items()}, (catalog or {}).get("items", [])


def _render_live_panel(
    icon: str,
    group_name: str,
    transport: str,
    *,
    content: str,
    done: bool,
) -> Panel:
    if content.strip():
        body = Markdown(content)
    elif done:
        body = Text("完成。", style="dim")
    else:
        body = Spinner("dots", text=Text(" 正在回复…", style="dim"), style="dim")

    badge = "Matrix · left" if transport == "matrix" else "Beeper local"
    title = f"{icon} {group_name} [dim]({badge})[/dim]"
    border = "green" if done else "cyan"
    return Panel(body, title=title, title_align="left", border_style=border, padding=(0, 1))


async def _stream_command(console: Console, base_url: str, slug: str, message: str) -> None:
    icon = ""
    group_name = slug
    transport = "beeper"
    content_parts: list[str] = []
    done = False

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=5.0), trust_env=False) as client:
            async with client.stream(
                "POST",
                f"{base_url}/api/agent/command/stream",
                json={"message": message, "project_slug": slug},
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="ignore")
                    console.print(f"[red]HTTP {resp.status_code}: {body[:200]}[/red]")
                    return

                with Live(
                    _render_live_panel(icon, group_name, transport, content="", done=False),
                    console=console,
                    refresh_per_second=12,
                    transient=False,
                ) as live:
                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str:
                            continue
                        try:
                            ev = json.loads(payload_str)
                        except Exception:
                            continue
                        etype = ev.get("type")
                        if etype == "meta":
                            icon = str(ev.get("icon") or icon)
                            group_name = str(ev.get("group_name") or group_name)
                            transport = str(ev.get("transport") or transport)
                        elif etype == "content_delta":
                            content_parts.append(str(ev.get("text") or ""))
                        elif etype == "done":
                            if ev.get("reply") is not None:
                                content_parts = [str(ev["reply"]).strip()]
                            done = True
                        else:
                            continue

                        live.update(
                            _render_live_panel(
                                icon,
                                group_name,
                                transport,
                                content="".join(content_parts),
                                done=done,
                            )
                        )
                        if done:
                            break
    except httpx.ConnectError:
        console.print(
            f"[bold red]Cannot reach CRMbot backend at {base_url}.[/bold red] "
            "Start it first with `./start.sh --headless`."
        )
    except Exception as exc:
        console.print(f"[red]Stream error: {exc}[/red]")


async def _clear_conversation(console: Console, base_url: str, slug: str, message: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            response = await client.post(
                f"{base_url}/api/agent/command",
                json={"message": message, "project_slug": slug},
            )
            response.raise_for_status()
            result = response.json()
        if isinstance(result, dict) and result.get("ok") and result.get("reply") == "已清空当前对话。":
            return True
        error = (result.get("reply") if isinstance(result, dict) else None) or "服务器未确认清空"
    except (httpx.HTTPError, ValueError) as exc:
        error = str(exc)
    console.print(Text(f"清空当前对话失败：{error}", style="red"))
    return False


def _completion_key_bindings(completer: CRMBotCompleter) -> KeyBindings:
    keys = KeyBindings()
    prompt_focused = has_focus(DEFAULT_BUFFER)
    menu_active = prompt_focused & has_completions
    pending_insert: asyncio.Task[None] | None = None

    @Condition
    def command_input() -> bool:
        app = get_app_or_none()
        return app is not None and bool(completer._prefix(app.current_buffer.document))

    @Condition
    def exact_clear_ready() -> bool:
        app = get_app_or_none()
        if app is None:
            return False
        buffer = app.current_buffer
        state = buffer.complete_state
        return (normalize_leading_slash(buffer.text.strip()).lower() == "/clear"
                and state is not None and state.current_completion is None)

    @Condition
    def waiting_for_completion() -> bool:
        return pending_insert is not None and not pending_insert.done()

    def apply_completion(buffer: Buffer, document: Document, item: Completion) -> None:
        start = document.cursor_position + item.start_position
        before = document.text[:start] + item.text
        buffer.complete_state = None
        buffer.set_document(Document(before + document.text_after_cursor, len(before)))
        if before.endswith(" ") and not document.text_after_cursor:
            buffer.start_completion()

    async def complete_when_ready(buffer: Buffer, document: Document) -> None:
        if buffer.document != document:
            return
        ready = asyncio.Event()

        def on_completions_changed(current: Buffer) -> None:
            state = current.complete_state
            if current.document != document or state is None or state.completions:
                ready.set()

        buffer.on_completions_changed += on_completions_changed
        try:
            if buffer.complete_state is None:
                buffer.start_completion()
            else:
                on_completions_changed(buffer)
            await ready.wait()
        finally:
            buffer.on_completions_changed -= on_completions_changed

        state = buffer.complete_state
        if (prompt_focused() and buffer.document == document and state
                and state.original_document == document and state.completions):
            apply_completion(buffer, document, state.current_completion or state.completions[0])

    @keys.add("tab", filter=prompt_focused & command_input)
    @keys.add("enter", filter=menu_active & ~exact_clear_ready)
    def insert_completion(event) -> None:
        nonlocal pending_insert
        if pending_insert is not None and not pending_insert.done():
            pending_insert.cancel()
        buffer = event.current_buffer
        document = buffer.document
        state = buffer.complete_state
        if state and state.completions and state.original_document == document:
            item = state.current_completion or state.completions[0]
        else:
            item = next(iter(completer.get_completions(document, CompleteEvent(completion_requested=True))), None)
        if item is None:
            pending_insert = event.app.create_background_task(complete_when_ready(buffer, document))
            return
        apply_completion(buffer, document, item)

    @keys.add("up", filter=menu_active)
    @keys.add("down", filter=menu_active)
    @keys.add("c-p", filter=menu_active)
    @keys.add("c-n", filter=menu_active)
    @keys.add("s-tab", filter=menu_active)
    def move_selection(event) -> None:
        state = event.current_buffer.complete_state
        if state is None or not state.completions:
            return
        backwards = event.key_sequence[-1].key in {Keys.Up, Keys.ControlP, Keys.BackTab}
        index = state.complete_index
        if index is None:
            next_index = len(state.completions) - 1 if backwards else 0
        else:
            next_index = (index + (-1 if backwards else 1)) % len(state.completions)
        # Move the menu highlight while keeping the original document available for typing.
        state.go_to_index(next_index)
        event.app.invalidate()

    @keys.add("escape", filter=prompt_focused & (has_completions | waiting_for_completion), eager=True)
    def close_completions(event) -> None:
        if pending_insert is not None:
            pending_insert.cancel()
        event.current_buffer.cancel_completion()

    @keys.add("c-j", filter=prompt_focused)
    def insert_newline(event) -> None:
        buffer = event.current_buffer
        buffer.cancel_completion()
        buffer.insert_text("\n", fire_event=False)

    return keys


async def run_cli(base_url: str, initial_bot: str | None = None) -> None:
    console = Console()
    base_url = base_url.rstrip("/")
    initial_bot = initial_bot.strip().lower() if initial_bot else None
    bots, repos_map, catalog = await _load_initial_metadata(base_url, initial_bot)
    if not bots:
        console.print(
            f"[yellow]Backend at {base_url} not reachable yet — start with `./start.sh --headless`.[/yellow]"
        )
        bots = [{"slug": initial_bot or "hypit", "name": initial_bot or "hypit", "icon": ""}]

    active_slug = (initial_bot or "").strip().lower()
    if not active_slug or not any(b["slug"] == active_slug for b in bots):
        active_bot = next((b for b in bots if b.get("is_active")), bots[0])
        active_slug = active_bot["slug"]

    def _get_bot(slug: str) -> dict[str, Any]:
        return next((b for b in bots if b["slug"] == slug), {"slug": slug, "name": slug, "icon": ""})

    completer = CRMBotCompleter(
        base_url,
        lambda: active_slug,
        bots_cache=bots,
        repos_cache=repos_map,
        catalog=catalog,
    )
    style = Style.from_dict(
        {
            "prompt": "bold ansicyan",
            "completion-menu.completion": "bg:#1e222a #d8dee9",
            "completion-menu.completion.current": "bg:#3b4252 #88c0d0 bold",
            "completion-menu.meta.completion": "bg:#1e222a #81a1c1",
            "completion-menu.meta.completion.current": "bg:#3b4252 #ebcb8b",
        }
    )
    histories: dict[str, InMemoryHistory] = defaultdict(InMemoryHistory)
    session: PromptSession[str] = PromptSession(
        completer=completer,
        complete_while_typing=True,
        history=histories[active_slug],
        key_bindings=_completion_key_bindings(completer),
        style=style,
    )

    bot_badges = "  ".join(f"{b.get('icon') or ''} [bold]{b['slug']}[/bold]".lstrip() for b in bots)
    console.print(
        Panel(
            f"[bold]CRMbot[/bold]  {bot_badges}\n"
            "[dim]输入 / 查看命令 · ↑↓ 选择 · 菜单内 Tab 或 Enter 填入 · Esc 关闭\n"
            "菜单关闭后 Enter 发送 · Ctrl+J 换行 · Ctrl+R 搜索历史 · /use 切换项目[/dim]",
            border_style="blue",
        )
    )

    while True:
        cur = _get_bot(active_slug)
        prompt_str = f"{cur.get('icon') or ''} [{active_slug}] › ".lstrip()
        session.default_buffer.history = histories[active_slug]
        try:
            text = await session.prompt_async(prompt_str)
        except (EOFError, KeyboardInterrupt):
            console.print("[dim]Bye![/dim]")
            break

        line = normalize_leading_slash(text.strip())
        if not line:
            continue

        low = line.lower()
        if low in ("/quit", "/exit", "quit", "exit"):
            console.print("[dim]Bye![/dim]")
            break

        if low == "/clear":
            if await _clear_conversation(console, base_url, active_slug, line):
                histories[active_slug] = InMemoryHistory()
                console.clear()
            continue

        if low.startswith(("/use ", "/bot ")):
            target = line.split(None, 1)[1].strip().lower()
            if any(b["slug"] == target for b in bots):
                active_slug = target
                nb = _get_bot(active_slug)
                console.print(f"[green]Switched to {nb['name']} ({active_slug})[/green]")
            else:
                console.print(f"[yellow]Unknown bot `{target}`. Available: {', '.join(b['slug'] for b in bots)}[/yellow]")
            continue

        await _stream_command(console, base_url, active_slug, line)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Signal-First CRMbot Codex-style interactive CLI")
    parser.add_argument(
        "--url",
        default=os.environ.get("CRMBOT_API_URL", f"http://127.0.0.1:{os.environ.get('BACKEND_PORT', '8765')}"),
        help="CRMbot backend URL (default: http://127.0.0.1:8765)",
    )
    parser.add_argument("--bot", default=None, help="Initial bot slug (e.g. hypit, agent-reach, vincentwei1021)")
    args = parser.parse_args(argv)
    asyncio.run(run_cli(args.url, initial_bot=args.bot))


if __name__ == "__main__":
    main(sys.argv[1:])

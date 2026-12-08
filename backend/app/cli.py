from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Iterable

import httpx
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.styles import Style
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.spinner import Spinner
from rich.text import Text

from .agent_daemon import SLASH_COMMANDS


LOCAL_CLI_COMMANDS: dict[str, str] = {
    "use": "Switch active bot in this CLI session (e.g. /use vincentwei1021)",
    "bot": "Alias for /use <slug> to switch active bot",
    "quit": "Exit the CRMbot interactive chat",
    "exit": "Exit the CRMbot interactive chat",
}


class CRMBotCompleter(Completer):
    """Codex-style live dropdown & Tab completer for / and \\ commands, subcommands, bots, and repos."""

    def __init__(
        self,
        base_url: str,
        get_active_slug,
        *,
        bots_cache: list[dict[str, Any]] | None = None,
        repos_cache: dict[str, list[str]] | None = None,
        remote_fetch: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.get_active_slug = get_active_slug
        self.bots_cache: list[dict[str, Any]] = list(bots_cache or [])
        self.repos_cache: dict[str, list[str]] = dict(repos_cache or {})
        self.remote_fetch = remote_fetch

    def _fetch_remote_completions(self, prefix: str, slug: str) -> list[dict[str, Any]]:
        if not self.remote_fetch:
            return []
        try:
            with httpx.Client(timeout=0.6, trust_env=False) as client:
                resp = client.get(
                    f"{self.base_url}/api/agent/completions",
                    params={"prefix": prefix, "project_slug": slug},
                )
            if resp.status_code == 200:
                return resp.json().get("items") or []
        except Exception:
            pass
        return []

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        text = document.text_before_cursor
        stripped = text.lstrip()
        if not stripped or stripped[0] not in ("/", "\\"):
            return

        prefix_char = stripped[0]
        after_prefix = stripped[1:]
        slug = self.get_active_slug()

        # Case 1: completing first token (/cmd)
        if " " not in after_prefix:
            frag = after_prefix.lower()
            start_pos = -len(stripped)
            seen: set[str] = set()

            # Local CLI commands first if matching
            for cname, desc in LOCAL_CLI_COMMANDS.items():
                if not frag or cname.startswith(frag):
                    seen.add(cname)
                    yield Completion(
                        f"{prefix_char}{cname}",
                        start_position=start_pos,
                        display=f"{prefix_char}{cname}",
                        display_meta=f"[CLI] {desc}",
                    )

            # Remote completions (if backend reachable) or local SLASH_COMMANDS fallback
            remote_items = self._fetch_remote_completions(stripped, slug)
            if remote_items:
                for item in remote_items:
                    ins = str(item.get("insert") or "").strip()
                    cmd_name = ins.lstrip("/\\").split()[0].lower() if ins else ""
                    if cmd_name and cmd_name in seen:
                        continue
                    if cmd_name:
                        seen.add(cmd_name)
                    yield Completion(
                        ins,
                        start_position=start_pos,
                        display=str(item.get("display") or ins),
                        display_meta=str(item.get("desc") or ""),
                    )
            else:
                for cname, meta in SLASH_COMMANDS.items():
                    if cname in seen:
                        continue
                    if not frag or cname.startswith(frag) or frag in cname:
                        seen.add(cname)
                        yield Completion(
                            f"{prefix_char}{cname}",
                            start_position=start_pos,
                            display=f"{prefix_char}{meta['usage']}",
                            display_meta=f"[{meta['category']}] {meta['desc']}",
                        )
            return

        # Case 2: completing arguments (/use <slug>, /matrix <subcmd>, /repos <repo>, etc.)
        parts = after_prefix.split()
        cmd = parts[0].lower()
        ends_with_space = stripped.endswith(" ")
        cur_word = "" if ends_with_space else parts[-1]
        start_pos = -len(cur_word)

        if cmd in ("use", "bot", "group"):
            for b in self.bots_cache:
                bslug = str(b.get("slug") or "")
                if not cur_word or bslug.startswith(cur_word.lower()):
                    icon = b.get("icon") or "🤖"
                    name = b.get("name") or bslug
                    yield Completion(
                        bslug,
                        start_position=start_pos,
                        display=f"{icon} {bslug}",
                        display_meta=name,
                    )
            return

        if cmd == "repos":
            repos = self.repos_cache.get(slug) or []
            for r in repos:
                if not cur_word or cur_word.lower() in r.lower():
                    yield Completion(
                        r,
                        start_position=start_pos,
                        display=r,
                        display_meta="Monitored repo",
                    )
            return

        # Delegate contextual subcommand completion to backend
        remote_items = self._fetch_remote_completions(stripped, slug)
        for item in remote_items:
            ins = str(item.get("insert") or "")
            # If backend returns full command, replace full stripped text
            if ins.startswith(prefix_char):
                yield Completion(
                    ins,
                    start_position=-len(stripped),
                    display=str(item.get("display") or ins),
                    display_meta=str(item.get("desc") or ""),
                )
            else:
                yield Completion(
                    ins,
                    start_position=start_pos,
                    display=str(item.get("display") or ins),
                    display_meta=str(item.get("desc") or ""),
                )


async def _load_initial_metadata(base_url: str) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    bots: list[dict[str, Any]] = []
    repos_map: dict[str, list[str]] = {}
    try:
        async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
            g_resp = await client.get(f"{base_url}/api/groups")
            if g_resp.status_code == 200:
                bots = g_resp.json().get("groups") or []
            s_resp = await client.get(f"{base_url}/api/sources")
            if s_resp.status_code == 200:
                for s in s_resp.json() or []:
                    ps = str(s.get("project_slug") or "")
                    ident = str(s.get("identifier") or "")
                    if ps and ident:
                        repos_map.setdefault(ps, []).append(ident)
    except Exception:
        pass
    return bots, repos_map


def _render_live_panel(
    icon: str,
    group_name: str,
    transport: str,
    *,
    step: str,
    thought: str,
    content: str,
    done: bool,
) -> Panel:
    renderables: list[Any] = []
    if not done:
        status_label = step or ("Thinking…" if not content else "Streaming reply…")
        renderables.append(Spinner("dots", text=Text(f" {status_label}", style="bold cyan")))
    if thought.strip():
        thought_lines = [ln.strip() for ln in thought.strip().splitlines() if ln.strip()]
        tail = "\n".join(thought_lines[-5:] if not done else thought_lines[:4])
        t_style = "dim italic" if done else "italic yellow"
        renderables.append(Text(f"✦ {tail}", style=t_style))
    if content.strip():
        renderables.append(Markdown(content))
    elif done:
        renderables.append(Text("(done)", style="dim"))

    badge = "Matrix · left" if transport == "matrix" else "Beeper local"
    title = f"{icon} {group_name} [dim]({badge})[/dim]"
    border = "green" if done else "cyan"
    return Panel(Group(*renderables), title=title, title_align="left", border_style=border, padding=(0, 1))


async def _stream_command(console: Console, base_url: str, slug: str, message: str) -> None:
    icon = "🤖"
    group_name = slug
    transport = "beeper"
    step = "Connecting…"
    thought_parts: list[str] = []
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
                    _render_live_panel(
                        icon, group_name, transport, step=step, thought="", content="", done=False
                    ),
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
                        elif etype == "step":
                            step = str(ev.get("text") or "").strip()
                        elif etype == "thought_delta":
                            thought_parts.append(str(ev.get("text") or ""))
                        elif etype == "content_delta":
                            content_parts.append(str(ev.get("text") or ""))
                        elif etype == "done":
                            final_reply = str(ev.get("reply") or "".join(content_parts)).strip()
                            final_thought = str(ev.get("thought") or "".join(thought_parts)).strip()
                            if final_reply:
                                content_parts = [final_reply]
                            if final_thought:
                                thought_parts = [final_thought]
                            done = True

                        live.update(
                            _render_live_panel(
                                icon,
                                group_name,
                                transport,
                                step=step,
                                thought="".join(thought_parts),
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


async def run_cli(base_url: str, initial_bot: str | None = None) -> None:
    console = Console()
    bots, repos_map = await _load_initial_metadata(base_url)
    if not bots:
        console.print(
            f"[yellow]Backend at {base_url} not reachable yet — start with `./start.sh --headless`.[/yellow]"
        )
        bots = [{"slug": initial_bot or "hypit", "name": initial_bot or "hypit", "icon": "🤖"}]

    active_slug = (initial_bot or "").strip().lower()
    if not active_slug or not any(b["slug"] == active_slug for b in bots):
        active_bot = next((b for b in bots if b.get("is_active")), bots[0])
        active_slug = active_bot["slug"]

    def _get_bot(slug: str) -> dict[str, Any]:
        return next((b for b in bots if b["slug"] == slug), {"slug": slug, "name": slug, "icon": "🤖"})

    completer = CRMBotCompleter(
        base_url,
        lambda: active_slug,
        bots_cache=bots,
        repos_cache=repos_map,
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
    session: PromptSession[str] = PromptSession(
        completer=completer,
        complete_while_typing=True,
        history=InMemoryHistory(),
        style=style,
    )

    bot_badges = "  ".join(f"{b.get('icon') or '🤖'} [bold]{b['slug']}[/bold]" for b in bots)
    console.print(
        Panel(
            f"[bold]Signal-First CRMbot Interactive CLI[/bold]\n"
            f"Bots: {bot_badges}\n"
            f"[dim]Type `/` for instant live dropdown + Tab autocomplete · append any question after `/repos`, `/prs`, `/issues`, `/topics` · `/use <slug>` to switch bot · `/quit` to exit.[/dim]",
            border_style="blue",
        )
    )

    while True:
        cur = _get_bot(active_slug)
        prompt_str = f"{cur.get('icon') or '🤖'} [{active_slug}] › "
        try:
            text = await session.prompt_async(prompt_str)
        except (EOFError, KeyboardInterrupt):
            console.print("[dim]Bye![/dim]")
            break

        line = text.strip()
        if not line:
            continue

        low = line.lower()
        if low in ("/quit", "/exit", "\\quit", "\\exit", "quit", "exit"):
            console.print("[dim]Bye![/dim]")
            break

        if low.startswith(("/use ", "/bot ", "\\use ", "\\bot ")):
            target = line.split(None, 1)[1].strip().lower()
            if any(b["slug"] == target for b in bots):
                active_slug = target
                nb = _get_bot(active_slug)
                console.print(f"[green]Switched to {nb.get('icon') or '🤖'} {nb['name']} ({active_slug})[/green]")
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

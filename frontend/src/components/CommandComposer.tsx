import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react';
import { History, Keyboard, Send, X } from 'lucide-react';
import { api } from '../api';
import type { CommandCompletion } from '../types';

export type { CommandCompletion } from '../types';

const quickCommands: CommandCompletion[] = [
  { insert: '/inbox', display: '/inbox', desc: '查看待处理事项' },
  { insert: '/updates', display: '/updates [平台]', desc: '查看跨平台最新动态', submenu: true },
  { insert: '/brief', display: '/brief [问题]', desc: '查看跨平台简报' },
  { insert: '/ask', display: '/ask <问题>', desc: '结合项目资料回答问题' },
  { insert: '/search', display: '/search <关键词>', desc: '搜索项目消息' },
  { insert: '/draft', display: '/draft <议题编号> [要求]', desc: '生成可审阅的回复草稿', submenu: true },
  { insert: '/help', display: '/help [命令或 all]', desc: '查看可用命令', submenu: true },
];
const localCommands: CommandCompletion[] = [
  ...quickCommands,
  { insert: '/clear', display: '/clear', desc: '清空当前对话' },
];

interface CommandComposerProps {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void | Promise<void>;
  history: string[];
  busy?: boolean;
  projectSlug?: string;
  label?: string;
  placeholder?: string;
  submitLabel?: string;
  commands?: readonly CommandCompletion[];
  resetRevision?: number;
  focusRevision?: number;
}

interface Selection { start: number; end: number }

function commandPrefix(value: string, selection: Selection) {
  const { start, end } = selection;
  if (start !== end || (start < value.length && !/\s/.test(value[start]))) return null;
  const text = value.slice(0, start);
  const command = text.trimStart();
  if (!/^\/[\w-]*(?: +[\w@./#-]+){0,2} *$/.test(command) || command.length > 64) return null;
  const query = command.trimEnd() === '/' ? '/' : command.toLowerCase().replace(/ +/g, ' ');
  return { text, query, hasArguments: query.includes(' ') };
}

export function normalizeCommandLeader(value: string) {
  return value.replace(/^(\s*)／/, '$1/');
}

function insertable(value: string) {
  return value.replace(/\s+[<[].*$/, '').trimEnd();
}

function isComposing(event: KeyboardEvent) {
  return event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229;
}

function isScopedShortcut(event: KeyboardEvent, key: string) {
  return event.ctrlKey && !event.metaKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === key;
}

function allowsArgumentLookup(query: string) {
  const separator = query.indexOf(' ');
  const command = query.slice(0, separator);
  const argument = query.slice(separator + 1);
  if (command === '/matrix' && argument.startsWith('bind ')) return false;
  if (['/draft', '/topic', '/resolve', '/snooze', '/help', '/updates', '/notify', '/sync', '/group'].includes(command)) {
    return !argument.includes(' ');
  }
  return true;
}

export function CommandComposer({
  value, onChange, onSubmit, history, busy = false, projectSlug,
  label = '输入司令部指令', placeholder = '输入 / 查看命令，或直接提问…', submitLabel = '执行', commands, resetRevision, focusRevision,
}: CommandComposerProps) {
  const id = useId();
  const input = useRef<HTMLTextAreaElement>(null);
  const historyInput = useRef<HTMLInputElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const cursor = useRef<number | null>(null);
  const pendingTab = useRef<string | null>(null);
  const latestReset = useRef(resetRevision);
  const latestFocus = useRef(focusRevision);
  const [selection, setSelection] = useState<Selection>({ start: value.length, end: value.length });
  const [focused, setFocused] = useState(false);
  const [composing, setComposing] = useState(false);
  const [dismissed, setDismissed] = useState<string | null>(null);
  const [highlight, setHighlight] = useState<number | null>(null);
  const [historyQuery, setHistoryQuery] = useState<string | null>(null);
  const [recall, setRecall] = useState<number | null>(null);
  const [shortcuts, setShortcuts] = useState(false);
  const [catalogue, setCatalogue] = useState<{ scope?: string; items: CommandCompletion[] } | null>(null);
  const [quickMenu, setQuickMenu] = useState<{ scope?: string; items: CommandCompletion[] } | null>(null);
  const [argumentSet, setArgumentSet] = useState<{ key: string; items: CommandCompletion[] } | null>(null);

  const items = commands ?? (catalogue?.scope === projectSlug ? catalogue?.items : undefined) ?? localCommands;
  const recent = Array.from(new Set(history.slice(-100).reverse().filter(message => (
    message.trim() && !/^\s*[/／\\]\s*matrix\s+bind(?:\s|$)/i.test(message)
  ))));
  const prefix = commandPrefix(value, selection);
  const searching = historyQuery !== null;
  const enabled = focused && !composing && !searching && dismissed !== value;
  const command = prefix?.query.split(' ')[0];
  const exact = items.find(item => insertable(item.insert).toLowerCase() === command);
  const argumentQuery = !commands && enabled && prefix?.hasArguments && exact?.submenu && allowsArgumentLookup(prefix.query)
    ? prefix.query : null;
  const argumentKey = argumentQuery ? `${projectSlug ?? ''}\0${argumentQuery}` : null;

  useLayoutEffect(() => {
    if (latestReset.current === resetRevision) return;
    latestReset.current = resetRevision;
    pendingTab.current = null;
    setHistoryQuery(null);
    setShortcuts(false);
    setHighlight(null);
    setRecall(null);
    setDismissed(value);
  }, [resetRevision, value]);

  useLayoutEffect(() => {
    if (latestFocus.current === focusRevision) return;
    latestFocus.current = focusRevision;
    input.current?.focus();
    input.current?.setSelectionRange(value.length, value.length);
    setSelection({ start: value.length, end: value.length });
  }, [focusRevision, value]);

  useEffect(() => {
    if (commands) return;
    const controller = new AbortController();
    api.getAgentCompletions('/', projectSlug, true, controller.signal).then(result => {
      if (!controller.signal.aborted && result.items?.length) setCatalogue({ scope: projectSlug, items: result.items });
    }).catch(() => {});
    api.getAgentCompletions('/', projectSlug, false, controller.signal).then(result => {
      if (!controller.signal.aborted && result.items?.length) setQuickMenu({ scope: projectSlug, items: result.items });
    }).catch(() => {});
    return () => controller.abort();
  }, [commands, projectSlug]);

  useEffect(() => {
    if (!argumentQuery || !argumentKey) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      api.getAgentCompletions(argumentQuery, projectSlug, false, controller.signal).then(result => {
        if (!controller.signal.aborted) setArgumentSet({ key: argumentKey, items: result.items });
      }).catch(() => {
        if (!controller.signal.aborted) setArgumentSet({ key: argumentKey, items: [] });
      });
    }, 100);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [argumentKey, argumentQuery, projectSlug]);

  useLayoutEffect(() => {
    if (cursor.current === null || !input.current) return;
    input.current.focus({ preventScroll: true });
    input.current.setSelectionRange(cursor.current, cursor.current);
    cursor.current = null;
  });

  useLayoutEffect(() => {
    if (searching) historyInput.current?.focus({ preventScroll: true });
  }, [searching]);

  useLayoutEffect(() => {
    const field = input.current;
    if (!field) return;
    field.style.height = 'auto';
    field.style.height = `${field.scrollHeight + 2}px`;
  }, [value]);

  const slashMatches = (() => {
    if (!prefix || !enabled) return [];
    if (prefix.hasArguments) {
      return argumentSet?.key === argumentKey ? argumentSet.items.filter(item => insertable(item.insert).toLowerCase().startsWith(prefix.query.trimEnd())) : [];
    }
    if (prefix.query === '/') {
      return commands ?? (quickMenu?.scope === projectSlug ? quickMenu?.items : undefined) ?? quickCommands;
    }
    const startsWith = items.filter(item => item.insert.toLowerCase().startsWith(prefix.query));
    if (exact) return [exact, ...startsWith.filter(item => item !== exact)];
    return startsWith.length ? startsWith : items.filter(item => item.insert.toLowerCase().includes(prefix.query.slice(1)));
  })();
  const matches = searching
    ? recent.filter(item => item.toLowerCase().includes(historyQuery.trim().toLowerCase())).slice(0, 8)
    : slashMatches.slice(0, 10).map(item => item.display);
  const active = Math.min(highlight ?? 0, matches.length - 1);
  const open = searching || matches.length > 0;

  useLayoutEffect(() => {
    if (pendingTab.current === null) return;
    if (pendingTab.current !== argumentKey || input.current !== document.activeElement) {
      pendingTab.current = null;
      return;
    }
    if (argumentSet?.key !== argumentKey) return;
    pendingTab.current = null;
    choose(0);
  });

  useLayoutEffect(() => {
    if (highlight === null || active < 0 || !list.current) return;
    const selected = list.current.children[active] as HTMLElement | undefined;
    if (!selected) return;
    const top = selected.offsetTop;
    const bottom = top + selected.offsetHeight;
    if (top < list.current.scrollTop) list.current.scrollTop = top;
    if (bottom > list.current.scrollTop + list.current.clientHeight) list.current.scrollTop = bottom - list.current.clientHeight;
  }, [active, highlight]);

  useEffect(() => {
    if (!open) return;
    const dismissOutside = (event: PointerEvent) => {
      if (event.target instanceof Node && !root.current?.contains(event.target)) {
        setHistoryQuery(null);
        setFocused(false);
        setDismissed(value);
        setHighlight(null);
      }
    };
    document.addEventListener('pointerdown', dismissOutside);
    return () => document.removeEventListener('pointerdown', dismissOutside);
  }, [open, value]);

  function put(text: string, position: number, keepSuggestions = false) {
    cursor.current = position;
    setSelection({ start: position, end: position });
    setFocused(true);
    setDismissed(keepSuggestions ? null : text);
    setHighlight(null);
    onChange(text);
  }

  function choose(index: number) {
    setRecall(null);
    if (searching) {
      const match = matches[index];
      if (match !== undefined) {
        setHistoryQuery(null);
        put(match, match.length);
      }
      return;
    }
    const item = slashMatches[index];
    if (!prefix || !item) return;
    const text = insertable(item.insert);
    const suffix = value.slice(prefix.text.length);
    const acceptsArgument = item.submenu || text !== item.insert || /\s+[<[]/.test(item.display);
    const insertion = text + (!suffix && acceptsArgument ? ' ' : '');
    put(insertion + suffix, insertion.length, Boolean(item.submenu && !suffix && !commands));
  }

  function browse(delta: number) {
    if (!matches.length) return;
    setHighlight(previous => ((previous ?? 0) + delta + matches.length) % matches.length);
  }

  function showHistory() {
    setHistoryQuery('');
    setHighlight(null);
    setRecall(null);
  }

  function closeHistory() {
    setHistoryQuery(null);
    setDismissed(value);
    setHighlight(null);
    input.current?.focus({ preventScroll: true });
  }

  function onHistoryKey(event: KeyboardEvent<HTMLInputElement>) {
    if (isComposing(event)) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      closeHistory();
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp' || isScopedShortcut(event, 'r')) {
      event.preventDefault();
      browse(event.key === 'ArrowUp' ? -1 : 1);
    } else if (event.key === 'Enter' || (event.key === 'Tab' && !event.shiftKey && active >= 0)) {
      event.preventDefault();
      choose(active);
    }
  }

  function onInputKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (composing || isComposing(event)) return;
    if (isScopedShortcut(event, 'r')) {
      event.preventDefault();
      showHistory();
      return;
    }
    if ((event.metaKey || event.ctrlKey) && !event.shiftKey && !event.altKey && event.key === '/') {
      event.preventDefault();
      setShortcuts(previous => !previous);
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    if (event.key === 'Escape' && (open || shortcuts || (enabled && prefix))) {
      event.preventDefault();
      event.stopPropagation();
      setDismissed(value);
      setHighlight(null);
      setShortcuts(false);
      return;
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      const delta = event.key === 'ArrowUp' ? -1 : 1;
      if (matches.length > 0) {
        event.preventDefault();
        browse(delta);
      } else if (recent.length > 0 && (recall !== null || (!value && delta < 0))) {
        event.preventDefault();
        const next = Math.min(recent.length - 1, (recall ?? -1) - delta);
        setRecall(next >= 0 ? next : null);
        const text = recent[next] ?? '';
        put(text, text.length);
      }
      return;
    }
    const hasIncompleteCommand = Boolean(prefix && (!prefix.hasArguments ? !exact : prefix.query.trim() !== command
      && !slashMatches.some(item => insertable(item.insert).toLowerCase() === prefix.query.trim())));
    if (event.key === 'Tab' && argumentKey && argumentSet?.key !== argumentKey) {
      if (pendingTab.current === argumentKey) {
        pendingTab.current = null;
      } else {
        event.preventDefault();
        pendingTab.current = argumentKey;
      }
      return;
    }
    if (active >= 0 && (event.key === 'Tab' || (event.key === 'Enter' && (highlight !== null || hasIncompleteCommand)))) {
      event.preventDefault();
      choose(active);
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      if (canSubmit) void onSubmit();
    }
  }

  function openCommands() {
    setHistoryQuery(null);
    setRecall(null);
    if (prefix) put(value, prefix.text.length, true);
    else {
      const draft = value ? `/ ${value}` : '/';
      put(draft, 1, true);
    }
  }

  function updateDraft(field: HTMLTextAreaElement, committed: boolean) {
    const { value: next, selectionStart: start, selectionEnd: end } = field;
    const draft = committed ? normalizeCommandLeader(next) : next;
    if (draft !== next && start === end) cursor.current = start;
    pendingTab.current = null;
    onChange(draft);
    setSelection({ start, end });
    setDismissed(null);
    setHighlight(null);
    setRecall(null);
  }

  const trimmed = value.trim();
  const canSubmit = !busy && Boolean(trimmed) && trimmed !== '/';
  const activeDescendant = open && active >= 0 ? `${id}-${active}` : undefined;

  return (
    <div ref={root} className="shrink-0 border-t border-[#1E222B] bg-[#0E1015] p-3"
      onBlur={event => {
        if (!event.relatedTarget || event.currentTarget.contains(event.relatedTarget as Node)) return;
        setFocused(false);
        setHighlight(null);
        setHistoryQuery(null);
      }}
    >
      {open && (
        <div className="mb-2 overflow-hidden rounded-lg border border-[#2C3344] bg-[#161A23]">
          {searching && (
            <div className="flex items-center gap-1 border-b border-[#272D3D] px-2 py-1">
              <input ref={historyInput} aria-label="搜索指令历史" aria-autocomplete="list" aria-controls={`${id}-options`}
                aria-activedescendant={activeDescendant} value={historyQuery} placeholder="搜索指令历史…"
                onChange={event => { setHistoryQuery(event.target.value); setHighlight(null); }} onKeyDown={onHistoryKey}
                className="min-h-11 min-w-0 flex-1 bg-transparent px-2 text-base text-[#EEF1F7] focus:outline-none sm:min-h-8 sm:text-sm" />
              <button type="button" aria-label="关闭历史搜索" onClick={closeHistory} className="grid size-11 shrink-0 place-items-center rounded text-[#9BA6BB] hover:bg-[#262D3C] sm:size-8"><X className="size-4" /></button>
            </div>
          )}
          <ul id={`${id}-options`} ref={list} role="listbox" aria-label={searching ? '历史指令' : '命令建议'} className="relative max-h-[min(32dvh,14rem)] overflow-y-auto overscroll-contain p-1">
            {matches.map((match, index) => {
              const item = searching ? undefined : slashMatches[index];
              return (
                <li key={`${index}-${match}`} role="presentation">
                  <button id={`${id}-${index}`} type="button" role="option" aria-selected={index === active} tabIndex={-1}
                    onMouseDown={event => event.preventDefault()} onClick={() => choose(index)}
                    className={`flex min-h-11 w-full min-w-0 flex-wrap items-baseline gap-x-3 rounded-md px-2.5 py-1.5 text-left transition sm:min-h-9 ${index === active ? 'bg-[#283146]' : 'hover:bg-[#222837]'}`}>
                    <span className="min-w-0 break-words font-mono text-xs text-[#ECF0FF] [overflow-wrap:anywhere]">{match}</span>
                    {item?.desc && <span className="text-xs text-[#A2ABBC]">{item.desc}</span>}
                  </button>
                </li>
              );
            })}
            {searching && !matches.length && <li role="presentation" className="px-3 py-2 text-xs text-[#A2ABBC]">没有匹配的历史指令</li>}
          </ul>
        </div>
      )}
      <form onSubmit={event => { event.preventDefault(); if (canSubmit) void onSubmit(); }} className="flex min-w-0 items-end gap-2">
        <button type="button" aria-label="命令列表" aria-expanded={open && !searching} title="命令列表" onClick={openCommands}
          className="grid size-11 shrink-0 place-items-center rounded-md border border-[#282E3C] text-base font-mono text-[#B9C3F3] hover:bg-[#202637] sm:size-9">/</button>
        <textarea ref={input} value={value} rows={1} aria-label={label} aria-autocomplete="list"
          aria-controls={open && !searching ? `${id}-options` : undefined} aria-activedescendant={!searching ? activeDescendant : undefined}
          placeholder={placeholder} onKeyDown={onInputKey}
          onFocus={() => setFocused(true)}
          onSelect={event => {
            const { selectionStart: start, selectionEnd: end } = event.currentTarget;
            setSelection(previous => previous.start === start && previous.end === end ? previous : { start, end });
          }}
          onCompositionStart={() => setComposing(true)} onCompositionEnd={event => {
            setComposing(false);
            if (normalizeCommandLeader(event.currentTarget.value) !== event.currentTarget.value) {
              updateDraft(event.currentTarget, true);
            }
          }}
          onChange={event => {
            const composingInput = event.nativeEvent instanceof InputEvent && event.nativeEvent.isComposing;
            updateDraft(event.currentTarget, !composing && !composingInput);
          }}
          className="min-h-11 min-w-0 max-h-32 flex-1 resize-none rounded-md border border-[#282E3C] bg-[#141720] px-2.5 py-2.5 text-base text-[#EEF1F7] placeholder-[#838CA0] focus:border-[#8793F8] focus:outline-none sm:min-h-9 sm:py-2 sm:text-sm" />
        <button type="submit" disabled={!canSubmit}
          className="inline-flex min-h-11 shrink-0 items-center gap-1.5 rounded-md bg-[#5E6AD2] px-2.5 text-xs font-medium text-white hover:bg-[#6E7AF0] disabled:opacity-45 sm:min-h-9 sm:px-3.5">
          <Send className="size-3.5" aria-hidden="true" />{submitLabel}
        </button>
      </form>
      <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-[#A2ABBC]">
        <button type="button" onClick={showHistory} className="inline-flex min-h-11 items-center gap-1.5 rounded px-1.5 text-left hover:text-white sm:min-h-7">
          <History className="size-3.5" aria-hidden="true" />历史
        </button>
        <button type="button" aria-expanded={shortcuts} onClick={() => setShortcuts(previous => !previous)} className="inline-flex min-h-11 items-center gap-1.5 rounded px-1.5 text-left hover:text-white sm:min-h-7">
          <Keyboard className="size-3.5" aria-hidden="true" />快捷键
        </button>
      </div>
      {shortcuts && (
        <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 rounded-md border border-[#282E3C] px-2.5 py-2 text-xs text-[#BCC5D7]">
          <span><kbd>↑ ↓</kbd> 选择</span><span><kbd>Tab</kbd> 补全</span><span><kbd>Esc</kbd> 收起</span>
          <span><kbd>Ctrl R</kbd> 搜历史</span><span><kbd>Shift Enter</kbd> 换行</span><span><kbd>Enter</kbd> 执行草稿</span>
        </div>
      )}
    </div>
  );
}

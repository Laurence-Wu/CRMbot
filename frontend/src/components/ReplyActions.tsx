import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react';
import { ArrowLeft, ChevronDown, LoaderCircle, MessageCircle, RotateCw, Search } from 'lucide-react';
import { api } from '../api';
import type { ReplyContext } from '../types';
import { BotMarkdown } from './BotMarkdown';

const platforms = new Set(['github', 'x', 'discord', 'reddit', 'slack', 'telegram', 'matrix', 'webhook']);
const contextCommands = new Set([
  '/ask', '/brief', '/briefing', '/breif', '/inbox', '/issues', '/links', '/open',
  '/prs', '/search', '/sources', '/topic', '/topics', '/updates',
]);
const topicView = /^topic-([1-9][0-9]{0,18})$/;

function getInteraction(request: string) {
  const [command = '', ...args] = request.trim().toLowerCase().split(/\s+/);
  if (!command || (command.startsWith('/') && !contextCommands.has(command))) return null;
  const [argument = ''] = args;
  const plain = args.length === 0;
  const briefing = ['/brief', '/briefing', '/breif'].includes(command);
  const updatePlatform = command === '/updates' && platforms.has(argument) ? argument : undefined;
  const requestedTopic = command === '/topic' && /^[1-9][0-9]{0,18}$/.test(argument.replace(/^#/, ''))
    ? argument.replace(/^#/, '') : undefined;

  let refreshView: string | undefined;
  if (briefing && plain) refreshView = 'brief';
  if (command === '/updates' && args.length <= 1 && (updatePlatform || plain || argument === 'all')) {
    refreshView = updatePlatform ?? 'updates';
  }
  if (command === '/topic' && requestedTopic && args.length === 1) refreshView = `topic-${requestedTopic}`;
  if (command === '/topics' && (plain || (args.length === 1 && argument === 'active'))) refreshView = 'topics';
  if (plain && ['/inbox', '/sources', '/prs', '/issues'].includes(command)) refreshView = command.slice(1);

  const topicList = command === '/topics' && (plain || (args.length === 1 && ['active', 'all', 'snoozed'].includes(argument)));
  const topicLinks = (plain && (briefing || command === '/inbox')) || topicList;
  if (requestedTopic) return { entry: `topic-${requestedTopic}`, entryLabel: '查看报告', refreshView, topicLinks };
  return { entry: updatePlatform ?? 'updates', entryLabel: '查看相关报告', refreshView, topicLinks };
}

function markdownTopicIds(markdown: string) {
  return new Set([...markdown.matchAll(/^\s*[-*] \*\*#([1-9][0-9]{0,18})\*\*/gm)].map((match) => match[1]));
}

type ContextView = {
  view: string;
  previous?: string;
  data?: ReplyContext;
  failed?: boolean;
};

export function InteractiveBotReply({ project, request, text, followUp, children }: {
  project: string;
  request?: string;
  text: string;
  followUp: (draft: string) => void;
  children?: ReactNode;
}) {
  const id = useId();
  const interaction = project && request ? getInteraction(request) : null;
  const contextRequest = useRef<AbortController | null>(null);
  const refreshRequest = useRef<AbortController | null>(null);
  const cache = useRef(new Map<string, ReplyContext>());
  const heading = useRef<HTMLHeadingElement>(null);
  const [current, setCurrent] = useState<ContextView>();
  const [catalog, setCatalog] = useState<ReplyContext>();
  const [snapshot, setSnapshot] = useState<{ original: string; updated: string }>();
  const [refreshing, setRefreshing] = useState(false);
  const [notice, setNotice] = useState('');
  const message = snapshot?.original === text ? snapshot.updated : text;
  const refreshView = interaction?.refreshView;
  const panelOpen = Boolean(current);
  const inlineTopicIds = useMemo(() => interaction?.topicLinks ? markdownTopicIds(message) : undefined,
    [interaction?.topicLinks, message]);

  useEffect(() => () => {
    contextRequest.current?.abort();
    refreshRequest.current?.abort();
  }, []);

  useEffect(() => {
    if (panelOpen) heading.current?.scrollIntoView?.({ block: 'nearest' });
  }, [panelOpen]);

  const navigate = useCallback(async (view: string, previous?: string) => {
    contextRequest.current?.abort();
    const cached = cache.current.get(view);
    setCurrent({ view, previous, data: cached });
    if (cached) return;

    const controller = new AbortController();
    contextRequest.current = controller;
    try {
      const data = await api.getReplyContext(project, view, controller.signal, true);
      if (controller.signal.aborted) return;
      cache.current.set(view, data);
      setCatalog(data);
      setCurrent({ view, previous, data });
    } catch {
      if (!controller.signal.aborted) setCurrent({ view, previous, failed: true });
    }
  }, [project]);

  async function refresh(view: string) {
    if (refreshRequest.current) return;
    const controller = new AbortController();
    refreshRequest.current = controller;
    setRefreshing(true);
    setNotice('');
    try {
      const data = await api.getReplyContext(project, view, controller.signal);
      if (controller.signal.aborted) return;
      setSnapshot({ original: text, updated: data.markdown });
      cache.current.set(view, data);
      setCatalog(data);
      setCurrent((shown) => shown?.view === view ? { ...shown, data, failed: false } : shown);
      setNotice(data.markdown.trim() === message.trim() ? '回复已是最新内容。' : '回复已更新。');
    } catch {
      if (!controller.signal.aborted) setNotice('无法更新回复。请重试。');
    } finally {
      if (refreshRequest.current === controller) refreshRequest.current = null;
      if (!controller.signal.aborted) setRefreshing(false);
    }
  }

  function toggle() {
    if (!interaction) return;
    if (current) {
      contextRequest.current?.abort();
      setCurrent(undefined);
    } else {
      void navigate(interaction.entry);
    }
  }

  const drillInto = useCallback((view: string, previous?: string) => {
    void navigate(view, previous);
    heading.current?.focus({ preventScroll: true });
  }, [navigate]);
  const openMessageTopic = useCallback((id: string) => drillInto(`topic-${id}`, 'updates'), [drillInto]);

  const activeTopic = current?.view.match(topicView)?.[1];
  const context = current?.data;
  const question = context?.question?.trim();
  const tabLabel = catalog?.tabs.find((tab) => tab.view === current?.view)?.label;
  const followUpText = activeTopic ? `/topic ${activeTopic} ${question}` : `/brief ${question}`;

  return (
    <>
      <BotMarkdown text={message} topicIds={inlineTopicIds} openTopic={openMessageTopic} />
      {children}
      {interaction && (
        <div className="reply-interaction">
          <div className="reply-interaction__toolbar">
            <button type="button" aria-expanded={Boolean(current)} aria-controls={`${id}-context`} onClick={toggle}>
              <Search aria-hidden />
              {interaction.entryLabel}
              <ChevronDown className="reply-interaction__chevron" aria-hidden />
            </button>
            {refreshView && (
              <button type="button" aria-busy={refreshing} aria-disabled={refreshing}
                onClick={() => void refresh(refreshView)}>
                {refreshing ? <LoaderCircle className="reply-interaction__spinner" aria-hidden /> : <RotateCw aria-hidden />}
                更新回复
              </button>
            )}
            <span className="reply-interaction__status" role="status">{notice}</span>
          </div>
          <section id={`${id}-context`} aria-labelledby={`${id}-heading`} hidden={!current} className="reply-interaction__panel">
            {current && (
              <>
                <h3 id={`${id}-heading`} ref={heading} tabIndex={-1} className="reply-interaction__heading">
                  {catalog?.title || '相关报告'}
                </h3>
                {catalog?.tabs?.length ? (
                  <nav aria-label="选择报告视图" className="reply-interaction__tabs">
                    {catalog.tabs.map(({ view, label, count }) => (
                      <button key={view} type="button" aria-pressed={current.view === view} onClick={() => void navigate(view)}>
                        {label}
                        {typeof count === 'number' && <span className="reply-interaction__count">{count}</span>}
                      </button>
                    ))}
                  </nav>
                ) : null}
                {activeTopic && (
                  <div className="reply-interaction__breadcrumb">
                    <button type="button" onClick={() => drillInto(current.previous || 'updates')}>
                      <ArrowLeft aria-hidden /> 返回报告
                    </button>
                    <span>报告 #{activeTopic}</span>
                  </div>
                )}
                <div className="reply-interaction__body" aria-label={activeTopic ? `报告 #${activeTopic}` : tabLabel} aria-busy={!context && !current.failed}>
                {context ? <BotMarkdown text={context.markdown} /> : current.failed ? (
                    <div className="reply-interaction__toolbar">
                      <span role="status">无法加载报告。</span>
                      <button type="button" onClick={() => void navigate(current.view, current.previous)}>重试</button>
                    </div>
                  ) : <p className="reply-interaction__status" role="status">正在加载…</p>}
                </div>
                {context?.comment_markdown && (
                  <aside className="reply-interaction__comments" aria-label="社区评论">
                    <h4>社区评论</h4>
                    <BotMarkdown text={context.comment_markdown} />
                  </aside>
                )}
                {question && (
                  <button className="reply-interaction__follow" type="button" onClick={() => followUp(followUpText)}>
                    <MessageCircle aria-hidden /><span>{question}</span>
                  </button>
                )}
              </>
            )}
          </section>
        </div>
      )}
    </>
  );
}

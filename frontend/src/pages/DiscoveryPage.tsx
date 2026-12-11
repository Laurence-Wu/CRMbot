import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Search,
  Plus,
  Check,
  Trash2,
  ExternalLink,
  RefreshCw,
  ShieldOff,
  Star,
  Radio,
  Flame,
  GitBranch,
  VolumeX,
  Archive,
  Sparkles,
  Link2,
} from 'lucide-react';
import { api } from '../api';
import type { DiscoveryItem, DiscoveryResponse, MonitoredSource, ProjectGroup } from '../types';
import { ChannelBadge, formatShortTime } from '../components/Badges';

interface DiscoveryPageProps {
  project: ProjectGroup;
  searchQuery?: string;
  redditOAuthConfigured: boolean;
  onSearch: (query: string) => void;
  onRefreshGlobal: () => Promise<void>;
  onSyncNow: () => Promise<void>;
  onOpenSettings: () => void;
  onToast: (msg: string, tone?: 'ok' | 'warn' | 'err') => void;
}

export function DiscoveryPage({
  project,
  searchQuery,
  redditOAuthConfigured,
  onSearch,
  onRefreshGlobal,
  onSyncNow,
  onOpenSettings,
  onToast,
}: DiscoveryPageProps) {
  const { slug } = project;
  const defaultQuery = project.query_keywords.split(/[,，]/, 1)[0].trim() || project.name || slug;
  const submittedQuery = searchQuery ?? defaultQuery;
  const [query, setQuery] = useState(submittedQuery);
  const [data, setData] = useState<DiscoveryResponse | null>(null);
  const [sources, setSources] = useState<MonitoredSource[]>([]);
  const [loading, setLoading] = useState(false);
  const [togglingKey, setTogglingKey] = useState<string | null>(null);
  const [customSub, setCustomSub] = useState('');
  const [customKw, setCustomKw] = useState('');
  const [customRepo, setCustomRepo] = useState('');
  const request = useRef<AbortController | null>(null);
  const currentQuery = useRef(submittedQuery);

  const loadDiscovery = useCallback(async (q: string) => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setData((previous) => previous?.query === q ? previous : null);
    setLoading(true);
    try {
      const [disc, srcs] = await Promise.all([
        api.discover(q, slug, controller.signal),
        api.listSources(slug, controller.signal),
      ]);
      if (controller.signal.aborted) return;
      setData(disc);
      setSources(srcs);
    } catch (e: any) {
      if (!controller.signal.aborted) onToast(`社区搜索失败: ${e.message}`, 'err');
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [onToast, slug]);

  useEffect(() => {
    currentQuery.current = submittedQuery;
    void loadDiscovery(submittedQuery);
    return () => request.current?.abort();
  }, [loadDiscovery, submittedQuery]);

  const handleToggleMonitor = async (item: DiscoveryItem) => {
    const key = `${item.source_type}:${item.identifier}`;
    setTogglingKey(key);
    try {
      if (item.monitored && item.monitored_id) {
        await api.deleteSource(item.monitored_id, slug);
        onToast(`已取消监控：${item.display_name}`, 'ok');
      } else {
        await api.addSource({
          project_slug: slug,
          source_type: item.source_type,
          identifier: item.identifier,
          display_name: item.display_name,
          description: item.description || item.recommended_reason || '',
          url: item.url || '',
          metadata: item.metadata || {},
        });
        onToast(`已添加来源：${item.display_name}`, 'ok');
      }
      await loadDiscovery(currentQuery.current);
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`操作失败: ${e.message}`, 'err');
    } finally {
      setTogglingKey(null);
    }
  };

  const handleRemoveSource = async (src: MonitoredSource) => {
    setTogglingKey(`src:${src.id}`);
    try {
      await api.deleteSource(src.id, slug);
      onToast(`已移除监控源：${src.display_name}`, 'ok');
      await loadDiscovery(currentQuery.current);
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`移除失败: ${e.message}`, 'err');
    } finally {
      setTogglingKey(null);
    }
  };

  const handleQuickAddCustom = async (
    source_type: string,
    rawVal: string,
    clearFn: () => void
  ) => {
    const val = rawVal.trim();
    if (!val) return;
    let identifier = val;
    let display_name = val;
    let url = '';
    if (source_type === 'reddit_subreddit') {
      identifier = val.startsWith('r/') ? val : `r/${val}`;
      display_name = identifier;
      url = `https://www.reddit.com/${identifier}`;
    } else if (source_type === 'github_repo') {
      url = `https://github.com/${val}`;
    } else if (source_type === 'reddit_keyword') {
      display_name = `关键词: ${val}`;
      url = `https://www.reddit.com/search/?q=${encodeURIComponent(val)}`;
    }
    try {
      await api.addSource({
        project_slug: slug,
        source_type,
        identifier,
        display_name,
        description: '主理人手动添加监控流',
        url,
      });
      clearFn();
      onToast(`已添加进监控：${display_name}`, 'ok');
      await loadDiscovery(currentQuery.current);
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`添加失败: ${e.message}`, 'err');
    }
  };

  const handleBeeperTriage = async (
    chatId: string,
    title: string,
    opts: { is_low_priority?: boolean; is_archived?: boolean }
  ) => {
    try {
      const res = await api.beeperTriageChat(chatId, opts);
      onToast(
        res.ok
          ? `Beeper 已分流「${title}」：${res.message}`
          : `Beeper 分流提示：${res.message}`,
        res.ok ? 'ok' : 'warn'
      );
      await loadDiscovery(currentQuery.current);
    } catch (e: any) {
      onToast(`Beeper 分流失败: ${e.message}`, 'err');
    }
  };

  const handleStartOAuth = async () => {
    try {
      const res = await api.startBeeperOAuth();
      if (res.authorize_url) {
        window.open(res.authorize_url, '_blank', 'noopener,noreferrer');
        onToast('已打开 Beeper OAuth2 PKCE 授权窗口，确认后自动回调生效', 'ok');
      } else {
        onToast(res.error || '无法启动 Beeper OAuth，请检查本机 Beeper Desktop 是否运行', 'warn');
      }
    } catch (e: any) {
      onToast(`启动 Beeper 授权失败: ${e.message}`, 'err');
    }
  };

  const redditLive = data?.reddit.live_reachable === true;
  const resultQuery = data?.query.toLowerCase();

  return (
    <div className="min-w-0 space-y-5 wrap-anywhere max-sm:[&_button]:min-h-11 max-sm:[&_input]:min-h-11 max-sm:[&_input]:text-base">
      {/* Search & Action Header */}
      <section className="rounded-xl border border-[#222630] bg-[#111318] p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="font-display text-sm font-semibold text-[#F0F2F7]">
              {project.name} 的社区来源
            </h2>
            <p className="mt-0.5 text-xs text-[#8A93A5]">
              搜索 GitHub、Reddit 和 Beeper 中的 Discord 或 X，并把相关来源加入当前项目。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={onSyncNow}
              className="inline-flex items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#6E7AF0] transition"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              立即同步已监控源 ({sources.filter((s) => s.enabled).length})
            </button>
          </div>
        </div>

        <form
          onSubmit={(e) => {
            e.preventDefault();
            const nextQuery = query.trim() || defaultQuery;
            setQuery(nextQuery);
            if (nextQuery === submittedQuery) void loadDiscovery(nextQuery);
            else onSearch(nextQuery);
          }}
          className="mt-3.5 flex flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center"
        >
          <div className="relative min-w-0 flex-1 sm:min-w-[240px]">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[#6B7487]" />
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label="社区搜索关键词"
              placeholder={`搜索社区来源，例如 ${defaultQuery}`}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] pl-8 pr-3 py-1.5 text-xs text-[#EDF0F6] placeholder-[#616A7D] focus:border-[#5E6AD2] focus:outline-none"
            />
          </div>
          <button
            type="submit"
            disabled={loading}
            className="inline-flex items-center justify-center gap-1.5 rounded-md border border-[#2E3545] bg-[#181C26] px-3 py-1.5 text-xs font-medium text-[#E1E5EF] hover:bg-[#222836] disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            {loading ? '扫描中...' : '重新扫描全渠道'}
          </button>
        </form>
      </section>

      {/* Active Monitored Pool */}
      <section className="rounded-xl border border-[#222630] bg-[#111318] p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Sparkles className="h-3.5 text-[#8A95F8] w-3.5" />
            <h3 className="text-xs font-semibold text-[#E8ECF4]">
              当前生效监控池（{sources.length}）
            </h3>
          </div>
          <span className="text-[11px] text-[#757E91]">
            每次点击「同步」都会从以下全部监控源拉取最新信号并自动三池分流
          </span>
        </div>

        {sources.length === 0 ? (
          <p className="text-xs text-[#727B8E]">
            暂未添加监控源，请在下方 GitHub / Reddit / Beeper 发现列表中点击「+ 添加进监控」。
          </p>
        ) : (
          <div className="flex flex-wrap gap-2">
            {sources.map((src) => (
              <div
                key={src.id}
                className="inline-flex max-w-full items-center gap-2 rounded-lg border border-[#282E3C] bg-[#151822] px-2.5 py-1.5 text-xs"
              >
                <ChannelBadge source={src.source_type} />
                <span className="min-w-0 font-medium text-[#E5E9F2]">{src.display_name}</span>
                {src.last_synced_at && (
                  <span className="font-mono text-[10px] text-[#666F82]">
                    {formatShortTime(src.last_synced_at)}
                  </span>
                )}
                <button
                  onClick={() => handleRemoveSource(src)}
                  disabled={togglingKey === `src:${src.id}`}
                  title="移除监控"
                  className="inline-flex shrink-0 items-center justify-center rounded p-0.5 text-[#757E91] hover:bg-rose-500/15 hover:text-rose-300 transition max-sm:min-w-11"
                >
                  <Trash2 className="h-3 w-3" />
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* Discovery Grid */}
      <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
        {/* 1. GitHub Discovery */}
        <section className="rounded-xl border border-[#222630] bg-[#111318] flex flex-col">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#1E222B] px-4 py-3">
            <div className="flex items-center gap-2">
              <GitBranch className="h-4 text-emerald-400 w-4" />
              <h3 className="text-xs font-semibold text-[#EDF0F6]">
                GitHub 仓库与生态发现
              </h3>
              <span className="rounded bg-[#191D26] px-1.5 py-0.5 font-mono text-[10px] text-[#8B94A6]">
                {data?.github.repos.length ?? 0}
              </span>
            </div>
            <div className="flex w-full min-w-0 items-center gap-1.5 sm:w-auto">
              <input
                value={customRepo}
                onChange={(e) => setCustomRepo(e.target.value)}
                aria-label="GitHub 仓库"
                placeholder="owner/repo"
                className="min-w-0 flex-1 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-[11px] text-[#E4E8F0] placeholder-[#5F687B] focus:border-[#5E6AD2] focus:outline-none sm:w-32"
              />
              <button
                onClick={() =>
                  handleQuickAddCustom('github_repo', customRepo, () => setCustomRepo(''))
                }
                className="shrink-0 rounded border border-[#2E3545] bg-[#191D27] px-2 py-1 text-[11px] text-[#D8DFEE] hover:bg-[#242B3A]"
              >
                + 添加
              </button>
            </div>
          </div>

          <div className="divide-y divide-[#1A1E27] sm:max-h-[420px] sm:overflow-y-auto">
            {(data?.github.repos || []).map((repo) => {
              const key = `${repo.source_type}:${repo.identifier}`;
              return (
                <div
                  key={key}
                  className="flex flex-col items-start justify-between gap-2 px-4 py-3 hover:bg-[#151821] transition sm:flex-row sm:gap-3"
                >
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-xs font-semibold text-[#EEF1F7]">
                        {repo.display_name}
                      </span>
                      {typeof repo.stars === 'number' && (
                        <span className="inline-flex items-center gap-0.5 text-[11px] font-mono text-amber-300/90">
                          <Star className="h-3 w-3" />
                          {repo.stars.toLocaleString()}
                        </span>
                      )}
                      {repo.language && (
                        <span className="rounded bg-[#1B1F2A] px-1.5 py-0.5 text-[10px] font-mono text-[#8E97A9]">
                          {repo.language}
                        </span>
                      )}
                      {repo.url && (
                        <a
                          href={repo.url}
                          target="_blank"
                          rel="noreferrer"
                          aria-label={`打开 ${repo.display_name}`}
                          className="inline-flex items-center justify-center text-[#6E788C] hover:text-[#B4BECE] max-sm:size-11"
                        >
                          <ExternalLink className="h-3 w-3" />
                        </a>
                      )}
                    </div>
                    <p className="text-xs text-[#919AB0] line-clamp-2">
                      {repo.description || 'GitHub 关联仓库'}
                    </p>
                  </div>

                  <button
                    disabled={togglingKey === key}
                    onClick={() => handleToggleMonitor(repo)}
                    className={`shrink-0 inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs font-medium transition ${
                      repo.monitored
                        ? 'border border-emerald-500/35 bg-emerald-500/12 text-emerald-300 hover:bg-rose-500/15 hover:text-rose-300 hover:border-rose-500/35'
                        : 'border border-[#31384A] bg-[#191D28] text-[#E1E6F2] hover:border-[#5E6AD2] hover:bg-[#5E6AD2]/15'
                    }`}
                  >
                    {repo.monitored ? (
                      <>
                        <Check className="h-3.5 w-3.5" />
                        已关注 · 移除
                      </>
                    ) : (
                      <>
                        <Plus className="h-3.5 w-3.5" />
                        添加进监控
                      </>
                    )}
                  </button>
                </div>
              );
            })}
            {!loading && (!data || data.github.repos.length === 0) && (
              <div className="p-6 text-center text-xs text-[#737C8F]">
                未检索到匹配的 GitHub 仓库，请尝试调整关键词或检查 gh auth status。
              </div>
            )}
          </div>
        </section>

        {/* 2. Beeper Discord & X Discovery (Explicitly skips WeChat) */}
        <section className="rounded-xl border border-[#222630] bg-[#111318] flex flex-col">
          <div className="border-b border-[#1E222B] px-4 py-3 flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <Radio className="h-4 text-indigo-400 w-4" />
              <h3 className="text-xs font-semibold text-[#EDF0F6]">
                Beeper 本地会话（Discord & X）
              </h3>
              <span className="inline-flex items-center gap-1 rounded-full border border-zinc-700/70 bg-zinc-800/70 px-2 py-0.5 text-[10px] text-[#9BA3B5]">
                <ShieldOff className="h-2.5 w-2.5" />
                WeChat 已显式跳过
                {data?.beeper.ignored_wechat_count
                  ? ` (${data.beeper.ignored_wechat_count})`
                  : ''}
              </span>
            </div>
            {!data?.beeper.authenticated && (
              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  onClick={handleStartOAuth}
                  className="inline-flex items-center gap-1 rounded-md bg-[#5E6AD2] px-2.5 py-1 text-[11px] font-medium text-white hover:bg-[#6E7AF0]"
                >
                  <Link2 className="h-3 w-3" />
                  一键 OAuth2 PKCE 授权
                </button>
                <button
                  onClick={onOpenSettings}
                  className="rounded-md border border-[#2D3444] bg-[#171B24] px-2 py-1 text-[11px] text-[#B9C1D2] hover:bg-[#212634]"
                >
                  填 Token
                </button>
              </div>
            )}
          </div>

          {data?.beeper.authenticated && (
            <div className="border-b border-[#1A1E27] bg-[#141720] px-4 py-2 flex flex-wrap items-center gap-2 text-[11px]">
              <span
                className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono ${
                  data.beeper.discord_status?.connected
                    ? 'border-indigo-500/35 bg-indigo-500/10 text-indigo-200'
                    : 'border-zinc-700 bg-zinc-800/60 text-zinc-400'
                }`}
              >
                Discord:
                {data.beeper.discord_status?.connected
                  ? ` ${data.beeper.discord_status.handle || '已连接'} (${data.beeper.discord_status.chat_count} 会话)`
                  : ' 未绑定'}
              </span>
              <span
                className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono ${
                  data.beeper.x_status?.connected
                    ? 'border-sky-500/35 bg-sky-500/10 text-sky-200'
                    : 'border-zinc-700 bg-zinc-800/60 text-zinc-400'
                }`}
              >
                X:
                {data.beeper.x_status?.connected
                  ? ` ${data.beeper.x_status.handle || '已连接'} (${data.beeper.x_status.chat_count} DM${
                      data.beeper.x_status.chat_count === 0 ? ' · 在线待私信' : ''
                    })`
                  : ' 未绑定'}
              </span>
            </div>
          )}

          <div className="divide-y divide-[#1A1E27] sm:max-h-[420px] sm:overflow-y-auto">
            {data && !data.beeper.authenticated ? (
              <div className="p-6 space-y-3">
                <div className="rounded-lg border border-indigo-500/25 bg-indigo-500/8 p-3.5 text-xs text-[#C7CEF0] space-y-1.5">
                  <div className="font-semibold text-[#E5E9FF]">
                    本机 Beeper Desktop API ({data.beeper.reachable ? '在线 · localhost:23373' : '未检测到端口'})
                  </div>
                  <p className="text-[#9AA5C7] leading-relaxed">
                    {data.beeper.message ||
                      '点击右上角「一键 OAuth2 PKCE 授权」完成本机授权，或前往 Settings 粘贴 Beeper Access Token。连接后将自动列出全部 Discord 频道与 X 会话，并严格过滤 WeChat。'}
                  </p>
                </div>
              </div>
            ) : (
              (data?.beeper.chats || []).map((chat) => {
                const key = `${chat.source_type}:${chat.identifier}`;
                return (
                  <div
                    key={key}
                    className="flex flex-col items-start justify-between gap-2 px-4 py-3 hover:bg-[#151821] transition sm:flex-row sm:gap-3"
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <ChannelBadge source={chat.source_type}/>
                        <span className="min-w-0 text-xs font-semibold text-[#EEF1F7] sm:truncate">
                          {chat.display_name}
                        </span>
                        {resultQuery && (
                          `${chat.display_name} ${chat.description}`.toLowerCase().includes(resultQuery) ||
                          (slug === 'hypit' && resultQuery === 'hypit' && chat.matched_hypit)
                        ) && (
                          <span className="rounded bg-[#5E6AD2]/20 border border-[#5E6AD2]/40 px-1.5 py-0.5 text-[10px] font-medium text-[#B8C0FF]">
                            符合搜索
                          </span>
                        )}
                        {chat.is_low_priority && (
                          <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-[10px] text-zinc-400">
                            低优
                          </span>
                        )}
                      </div>
                      <p className="text-xs text-[#8D96A8] line-clamp-1">
                        {chat.description || 'Beeper 会话'}
                      </p>
                      <div className="flex flex-wrap items-center gap-2 pt-0.5">
                        <button
                          onClick={() =>
                            handleBeeperTriage(chat.identifier, chat.display_name, {
                              is_low_priority: true,
                            })
                          }
                          className="inline-flex items-center gap-1 text-[11px] text-[#7D879B] hover:text-amber-300"
                        >
                          <VolumeX className="h-3 w-3" />
                          标为低优
                        </button>
                        <button
                          onClick={() =>
                            handleBeeperTriage(chat.identifier, chat.display_name, {
                              is_archived: true,
                            })
                          }
                          className="inline-flex items-center gap-1 text-[11px] text-[#7D879B] hover:text-sky-300"
                        >
                          <Archive className="h-3 w-3" />
                          归档降噪
                        </button>
                      </div>
                    </div>

                    <button
                      disabled={togglingKey === key}
                      onClick={() => handleToggleMonitor(chat)}
                      className={`shrink-0 inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs font-medium transition ${
                        chat.monitored
                          ? 'border border-emerald-500/35 bg-emerald-500/12 text-emerald-300 hover:bg-rose-500/15 hover:text-rose-300 hover:border-rose-500/35'
                          : 'border border-[#31384A] bg-[#191D28] text-[#E1E6F2] hover:border-[#5E6AD2] hover:bg-[#5E6AD2]/15'
                      }`}
                    >
                      {chat.monitored ? (
                        <>
                          <Check className="h-3.5 w-3.5" />
                          已关注 · 移除
                        </>
                      ) : (
                        <>
                          <Plus className="h-3.5 w-3.5" />
                          添加进监控
                        </>
                      )}
                    </button>
                  </div>
                );
              })
            )}
          </div>
        </section>

        {/* 3. Reddit Recommended Subreddits & Keyword Streams */}
        <section className="xl:col-span-2 rounded-xl border border-[#222630] bg-[#111318] flex flex-col">
          <div className="border-b border-[#1E222B] px-4 py-3 flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <Flame className="h-4 text-orange-400 w-4" />
              <h3 className="text-xs font-semibold text-[#EDF0F6]">
                Reddit 板块和关键词
              </h3>
              <span
                className={`rounded-full px-2 py-0.5 text-[10px] font-medium border ${
                  redditLive
                    ? 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30'
                    : 'bg-amber-500/10 text-amber-300 border-amber-500/30'
                }`}
              >
                {!redditOAuthConfigured ? '需要 OAuth 授权' : redditLive ? '已连接' : data ? '暂未连接' : '待检查'}
              </span>
            </div>

            <div className="flex w-full min-w-0 flex-col gap-2 sm:w-auto sm:flex-row sm:flex-wrap sm:items-center">
              <div className="flex min-w-0 items-center gap-1">
                <input
                  value={customSub}
                  onChange={(e) => setCustomSub(e.target.value)}
                  aria-label="Reddit 板块"
                  placeholder="r/Subreddit"
                  className="min-w-0 flex-1 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-[11px] text-[#E4E8F0] placeholder-[#5F687B] focus:border-[#5E6AD2] focus:outline-none sm:w-28"
                />
                <button
                  onClick={() =>
                    handleQuickAddCustom('reddit_subreddit', customSub, () => setCustomSub(''))
                  }
                  className="shrink-0 rounded border border-[#2E3545] bg-[#191D27] px-2 py-1 text-[11px] text-[#D8DFEE] hover:bg-[#242B3A]"
                >
                  + 板块
                </button>
              </div>
              <div className="flex min-w-0 items-center gap-1">
                <input
                  value={customKw}
                  onChange={(e) => setCustomKw(e.target.value)}
                  aria-label="Reddit 关键词"
                  placeholder="关键词流"
                  className="min-w-0 flex-1 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-[11px] text-[#E4E8F0] placeholder-[#5F687B] focus:border-[#5E6AD2] focus:outline-none sm:w-28"
                />
                <button
                  onClick={() =>
                    handleQuickAddCustom('reddit_keyword', customKw, () => setCustomKw(''))
                  }
                  className="shrink-0 rounded border border-[#2E3545] bg-[#191D27] px-2 py-1 text-[11px] text-[#D8DFEE] hover:bg-[#242B3A]"
                >
                  + 关键词
                </button>
              </div>
            </div>
          </div>

          {(!redditOAuthConfigured || (data?.reddit.note && !redditLive)) && (
            <div className="flex flex-wrap items-center gap-x-3 border-b border-[#1A1E27] bg-[#141720] px-4 py-2 text-[11px] text-[#95A0B5]">
              <span>{redditOAuthConfigured ? data?.reddit.note : '可以先添加来源。同步和搜索需要已获批准的 Reddit 应用凭据。'}</span>
              {!redditOAuthConfigured && (
                <button type="button" onClick={onOpenSettings} className="font-medium text-[#B8C0FF] hover:underline">
                  打开设置
                </button>
              )}
            </div>
          )}

          <div className="grid grid-cols-1 lg:grid-cols-2 divide-y lg:divide-y-0 lg:divide-x divide-[#1E222B]">
            <div className="p-4 space-y-2.5">
              <div className="text-[11px] font-semibold uppercase tracking-wider text-[#7A8396]">
                相关板块
              </div>
              <div className="space-y-2">
                {(data?.reddit.subreddits || []).map((sub) => {
                  const key = `${sub.source_type}:${sub.identifier}`;
                  return (
                    <div
                      key={key}
                      className="flex flex-col items-start justify-between gap-2 rounded-lg border border-[#222630] bg-[#151822] px-3 py-2.5 sm:flex-row sm:gap-3"
                    >
                      <div className="min-w-0 space-y-0.5">
                        <div className="flex items-center gap-1.5">
                          <span className="font-mono text-xs font-semibold text-orange-300">
                            {sub.display_name}
                          </span>
                          {sub.url && (
                            <a
                              href={sub.url}
                              target="_blank"
                              rel="noreferrer"
                              aria-label={`打开 ${sub.display_name}`}
                              className="inline-flex shrink-0 items-center justify-center text-[#6E788C] hover:text-[#B4BECE] max-sm:size-11"
                            >
                              <ExternalLink className="h-3 w-3" />
                            </a>
                          )}
                        </div>
                        <p className="text-xs text-[#919AB0]">
                          {sub.description || sub.recommended_reason}
                        </p>
                      </div>
                      <button
                        disabled={togglingKey === key}
                        onClick={() => handleToggleMonitor(sub)}
                        className={`shrink-0 inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs font-medium transition ${
                          sub.monitored
                            ? 'border border-emerald-500/35 bg-emerald-500/12 text-emerald-300 hover:bg-rose-500/15 hover:text-rose-300 hover:border-rose-500/35'
                            : 'border border-[#31384A] bg-[#191D28] text-[#E1E6F2] hover:border-[#5E6AD2] hover:bg-[#5E6AD2]/15'
                        }`}
                      >
                        {sub.monitored ? (
                          <>
                            <Check className="h-3.5 w-3.5" />
                            已关注 · 移除
                          </>
                        ) : (
                          <>
                            <Plus className="h-3.5 w-3.5" />
                            添加进监控
                          </>
                        )}
                      </button>
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="p-4 space-y-3">
              <div className="text-[11px] font-semibold uppercase tracking-wider text-[#7A8396]">
                关键词订阅
              </div>
              <div className="space-y-2">
                {(data?.reddit.keywords || []).map((kw) => {
                  const key = `${kw.source_type}:${kw.identifier}`;
                  return (
                    <div
                      key={key}
                      className="flex flex-col items-start justify-between gap-2 rounded-lg border border-[#222630] bg-[#151822] px-3 py-2 sm:flex-row sm:items-center sm:gap-3"
                    >
                      <div className="min-w-0">
                        <div className="text-xs font-medium text-[#E8ECF4]">
                          {kw.display_name}
                        </div>
                        <div className="text-[11px] text-[#838C9E]">{kw.description}</div>
                      </div>
                      <button
                        disabled={togglingKey === key}
                        onClick={() => handleToggleMonitor(kw)}
                        className={`shrink-0 inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition ${
                          kw.monitored
                            ? 'border border-emerald-500/35 bg-emerald-500/12 text-emerald-300 hover:bg-rose-500/15 hover:text-rose-300'
                            : 'border border-[#31384A] bg-[#191D28] text-[#E1E6F2] hover:border-[#5E6AD2]'
                        }`}
                      >
                        {kw.monitored ? (
                          <>
                            <Check className="h-3 w-3" />
                            已关注 · 移除
                          </>
                        ) : (
                          <>
                            <Plus className="h-3 w-3" />
                            添加进监控
                          </>
                        )}
                      </button>
                    </div>
                  );
                })}
              </div>

              {data && data.reddit.live_posts.length > 0 && (
                <div className="pt-2 space-y-1.5">
                  <div className="text-[11px] font-semibold uppercase tracking-wider text-[#7A8396]">
                    实时命中帖子预览
                  </div>
                  {data.reddit.live_posts.slice(0, 5).map((p, i) => (
                    <a
                      key={i}
                      href={p.url}
                      target="_blank"
                      rel="noreferrer"
                      className="block rounded-md border border-[#222630] bg-[#13161E] px-3 py-2 hover:border-[#394156] transition"
                    >
                      <div className="text-xs text-[#E4E8F2] line-clamp-1">{p.title}</div>
                      <div className="mt-0.5 text-[11px] text-[#788296] font-mono">
                        {p.subreddit} · {p.author}
                      </div>
                    </a>
                  ))}
                </div>
              )}
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}

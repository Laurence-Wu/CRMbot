import React, { useCallback, useEffect, useState } from 'react';
import {
  Terminal,
  Inbox,
  Compass,
  Brain,
  Settings,
  RefreshCw,
  Sparkles,
  Plus,
  Shield,
  CheckCircle2,
  AlertTriangle,
  XCircle,
} from 'lucide-react';
import { api } from './api';
import type { BriefingData, SystemStatus, Topic } from './types';
import { CommandRoomPage } from './pages/CommandRoomPage';
import { SignalsPage } from './pages/SignalsPage';
import { DiscoveryPage } from './pages/DiscoveryPage';
import { MemoryPage } from './pages/MemoryPage';
import { SettingsPage } from './pages/SettingsPage';
import { TopicDrawer } from './components/TopicDrawer';
import { ProjectAccessStrip } from './components/ProjectAccessStrip';

type NavTab = 'command' | 'signals' | 'discovery' | 'memory' | 'settings';

interface ToastState {
  id: number;
  msg: string;
  tone: 'ok' | 'warn' | 'err';
}

export default function App() {
  const [activeTab, setActiveTab] = useState<NavTab>('command');
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [briefing, setBriefing] = useState<BriefingData | null>(null);
  const [topics, setTopics] = useState<Topic[]>([]);
  const [statusFilter, setStatusFilter] = useState<string>('active');
  const [sortBy, setSortBy] = useState<string>('recent');
  const [selectedTopicId, setSelectedTopicId] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [toast, setToast] = useState<ToastState | null>(null);
  const [discoveryQueries, setDiscoveryQueries] = useState<Record<string, string>>({});
  const activeProject = status?.active_group;

  const showToast = useCallback((msg: string, tone: 'ok' | 'warn' | 'err' = 'ok') => {
    const id = Date.now();
    setToast({ id, msg, tone });
    setTimeout(() => {
      setToast((prev) => (prev && prev.id === id ? null : prev));
    }, 4500);
  }, []);

  const refreshData = useCallback(async () => {
    setLoading(true);
    try {
      const [st, br, tp] = await Promise.all([
        api.getStatus(),
        api.getBriefing(),
        api.listTopics({ status: statusFilter, sort_by: sortBy }),
      ]);
      setStatus(st);
      setBriefing(br);
      setTopics(tp);
    } catch (e: any) {
      showToast(`数据刷新失败: ${e.message}`, 'err');
    } finally {
      setLoading(false);
    }
  }, [statusFilter, sortBy, showToast]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const tabParam = params.get('tab') as NavTab | null;
    if (tabParam && ['command', 'signals', 'discovery', 'memory', 'settings'].includes(tabParam)) {
      setActiveTab(tabParam);
    }
    if (params.get('beeper') === 'connected') {
      showToast('Beeper OAuth2 PKCE 授权成功，WeChat 已自动跳过', 'ok');
      window.history.replaceState({}, '', window.location.pathname);
    }
  }, [showToast]);

  useEffect(() => {
    refreshData();
  }, [refreshData]);

  const handleLoadSandbox = async () => {
    setSyncing(true);
    try {
      const res = await api.loadSandbox();
      showToast(
        `已导入 hypit 四渠道高仿真沙盒（${res.total_sandbox_items} 条：信号 ${
          res.by_pool.signal || 0
        } · 咨询 ${res.by_pool.support_faq || 0} · 拦截噪音 ${res.by_pool.noise || 0}）`,
        'ok'
      );
      await refreshData();
    } catch (e: any) {
      showToast(`导入沙盒失败: ${e.message}`, 'err');
    } finally {
      setSyncing(false);
    }
  };

  const handleSync = async (projectSlug?: string) => {
    setSyncing(true);
    try {
      const res = await api.runSync(projectSlug);
      const errNote = res.errors.length > 0 ? `（${res.errors.length} 项提示）` : '';
      showToast(
        `已完成 ${res.synced_sources.length} 个监控源同步，新增入库 ${res.inserted} 条信号${errNote}`,
        res.errors.length > 0 ? 'warn' : 'ok'
      );
      await refreshData();
    } catch (e: any) {
      showToast(`同步失败: ${e.message}`, 'err');
    } finally {
      setSyncing(false);
    }
  };

  const selectedTopic =
    selectedTopicId !== null
      ? topics.find((t) => t.id === selectedTopicId) ||
        briefing?.top_topics.find((t) => t.id === selectedTopicId) ||
        null
      : null;

  const navItems: Array<{
    id: NavTab;
    label: string;
    shortLabel: string;
    icon: React.ReactNode;
    badge?: number;
  }> = [
    {
      id: 'command',
      label: '司令部简报',
      shortLabel: '简报',
      icon: <Terminal className="h-4 w-4" />,
      badge: briefing?.borderline_spot_checks.length || undefined,
    },
    {
      id: 'signals',
      label: '去重信号流',
      shortLabel: '信号',
      icon: <Inbox className="h-4 w-4" />,
      badge: briefing ? briefing.active_topics_count + briefing.resurfaced_count : undefined,
    },
    {
      id: 'discovery',
      label: '社区发现',
      shortLabel: '发现',
      icon: <Compass className="h-4 w-4" />,
    },
    {
      id: 'memory',
      label: '三层记忆审计',
      shortLabel: '记忆',
      icon: <Brain className="h-4 w-4" />,
    },
    {
      id: 'settings',
      label: '连接与配置',
      shortLabel: '设置',
      icon: <Settings className="h-4 w-4" />,
    },
  ];

  const pageTitle: Record<NavTab, { title: string; subtitle: string }> = {
    command: {
      title: '司令部房间 · Command Room',
      subtitle: '每日去重简报、3 秒灰区盲盒抽检与自然语言立规矩 / Pre-Flight 预演',
    },
    signals: {
      title: '跨渠道去重信号流 · Signal Feed',
      subtitle: '无黑盒打分 · 仅呈现 7 项客观事实维度 · 拍板权归主理人',
    },
    discovery: {
      title: '生态列表发现与一键接入 · Discovery',
      subtitle: '自动检索 GitHub / Reddit / Beeper (Discord & X) 并直接增删监控源',
    },
    memory: {
      title: '三层持续学习记忆 · Memory Inspector',
      subtitle: '规则晋升门槛、版本 Diff 回滚、One-ID 档案与灰区判例',
    },
    settings: {
      title: '连接与配置 · Integrations & Settings',
      subtitle: 'DeepSeek dev_02 密钥热接入、Beeper OAuth2 PKCE 与唤醒阈值',
    },
  };

  const selectTab = (tab: NavTab) => {
    if (tab !== activeTab) setToast(null);
    setActiveTab(tab);
    window.scrollTo(0, 0);
  };

  const toastNotice = toast && (
    <div role={toast.tone === 'err' ? 'alert' : 'status'} className="app-toast pointer-events-none fixed bottom-5 right-5 z-[60] max-w-md rounded-lg border px-3.5 py-2.5 text-xs shadow-2xl flex items-center gap-2 bg-[#141720] border-[#2E3648] text-[#ECF0F7]">
      {toast.tone === 'ok' && <CheckCircle2 className="h-4 shrink-0 text-emerald-400 w-4" />}
      {toast.tone === 'warn' && <AlertTriangle className="h-4 shrink-0 text-amber-400 w-4" />}
      {toast.tone === 'err' && <XCircle className="h-4 shrink-0 text-rose-400 w-4" />}
      <span>{toast.msg}</span>
    </div>
  );

  return (
    <div className="app-shell flex bg-[#0B0C0E] text-[#E6E8EC]">
      <aside className="app-sidebar flex w-[236px] shrink-0 flex-col justify-between border-r border-[#1D2028] bg-[#0E1014] sticky top-0 h-screen">
        <div className="app-nav-inner p-3.5 space-y-5">
          <div className="hidden lg:flex items-center gap-2.5 px-1.5 pt-1">
            <div className="h-7 w-7 rounded-lg bg-[#5E6AD2]/20 border border-[#5E6AD2]/45 flex items-center justify-center">
              <Shield className="h-4 text-[#95A0FF] w-4" />
            </div>
            <div>
              <div className="font-display text-sm font-semibold tracking-tight text-[#F3F5FA] leading-none">
                Signal-First
              </div>
              <div className="mt-1 font-mono text-[10px] text-[#778094] leading-none">
                hypit · Attention Firewall
              </div>
            </div>
          </div>

          <nav className="app-nav" aria-label="主导航">
            {navItems.map((item) => {
              const active = activeTab === item.id;
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => selectTab(item.id)}
                  aria-label={item.label}
                  aria-current={active ? 'page' : undefined}
                  className={`app-nav-button w-full flex items-center justify-between rounded-lg px-2.5 py-2 text-xs font-medium transition ${
                    active
                      ? 'bg-[#191D28] text-[#F2F4FA] border border-[#293042]'
                      : 'text-[#8C95A8] hover:text-[#E2E6F0] hover:bg-[#141720] border border-transparent'
                  }`}
                >
                  <span className="app-nav-item flex items-center gap-2.5">
                    <span aria-hidden="true" className={active ? 'text-[#8F9BFF]' : 'text-[#6A7387]'}>
                      {item.icon}
                    </span>
                    <span className="hidden lg:inline">{item.label}</span>
                    <span className="lg:hidden">{item.shortLabel}</span>
                  </span>
                  {item.badge !== undefined && item.badge > 0 && (
                    <span className="hidden lg:inline rounded-full bg-[#242938] px-1.5 py-0.5 font-mono text-[10px] text-[#BCC4D8]">
                      {item.badge}
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        <div className="hidden lg:block p-3.5 border-t border-[#1C2029] space-y-2 text-[11px]">
          <div className="font-mono text-[10px] uppercase tracking-wider text-[#626B7E]">
            实时数据源状态
          </div>
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-[#96A0B4]">GitHub (gh CLI)</span>
              <span
                className={`font-mono ${
                  status?.github.authenticated ? 'text-emerald-400' : 'text-amber-300'
                }`}
              >
                {status?.github.authenticated ? status.github.user || 'ON' : '未登录'}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-[#96A0B4]">Discord</span>
              <span
                className={`font-mono ${
                  status?.beeper.discord_status?.connected
                    ? 'text-emerald-400'
                    : 'text-amber-300'
                }`}
              >
                {status?.beeper.discord_status?.connected
                  ? `${status.beeper.discord_status.handle || 'ON'} · ${status.beeper.discord_status.chat_count}`
                  : '未连接'}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-[#96A0B4]">X (Twitter)</span>
              <span
                className={`font-mono ${
                  status?.beeper.x_status?.connected
                    ? 'text-emerald-400'
                    : 'text-amber-300'
                }`}
              >
                {status?.beeper.x_status?.connected
                  ? `${status.beeper.x_status.handle || 'ON'} · ${status.beeper.x_status.chat_count} DM`
                  : '未连接'}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-[#96A0B4]">DeepSeek (dev_02)</span>
              <span
                className={`font-mono ${
                  status?.deepseek.configured && !status.deepseek.last_error
                    ? 'text-emerald-400'
                    : 'text-amber-300'
                }`}
              >
                {status?.deepseek.configured && !status.deepseek.last_error
                  ? '已配置'
                  : '规则兜底'}
              </span>
            </div>
          </div>
        </div>
      </aside>

      <div className="flex-1 min-w-0 flex flex-col">
        <header className="app-header lg:sticky lg:top-0 z-20 border-b border-[#1D2028] bg-[#0B0C0E]/90 lg:backdrop-blur px-6 py-3.5 flex flex-wrap items-center justify-between gap-3">
          <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2">
            <div className="min-w-0">
              <h1 className="font-display text-base font-semibold text-[#F3F5FA]">
                {pageTitle[activeTab].title}
              </h1>
              <p className="text-xs text-[#7E879A]">{pageTitle[activeTab].subtitle}</p>
            </div>
            <a
              href={activeProject ? `/bot-creator?project=${encodeURIComponent(activeProject.slug)}` : '/bot-creator'}
              className="inline-flex min-h-8 items-center gap-1.5 rounded-md border border-[#2C3344] bg-[#141822] px-2.5 text-xs font-medium text-[#D7DDEC] transition hover:bg-[#1C2130] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#919CFF]"
            >
              <Plus className="h-3.5 w-3.5 text-[#919CFF]" aria-hidden="true" />
              Bot Creator
            </a>
          </div>

          <div className="app-header-actions flex items-center gap-2">
            <button
              onClick={handleLoadSandbox}
              disabled={syncing}
              className="inline-flex items-center gap-1.5 rounded-md border border-[#2C3344] bg-[#141822] px-3 py-1.5 text-xs font-medium text-[#D7DDEC] hover:bg-[#1C2130] disabled:opacity-50 transition"
            >
              <Sparkles className="h-3.5 text-[#919CFF] w-3.5" />
              导入 hypit 沙盒
            </button>
            <button
              onClick={() => handleSync()}
              disabled={syncing}
              className="inline-flex items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#6E7AF0] disabled:opacity-50 transition"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${syncing ? 'animate-spin' : ''}`} />
              {syncing ? '同步中...' : '同步真实数据源'}
            </button>
          </div>
          {activeProject && <ProjectAccessStrip key={activeProject.slug} project={activeProject} />}
        </header>

      <main className="app-main flex-1 min-w-0 p-6 max-w-[1440px] w-full mx-auto">
          {activeTab === 'command' && (
            <CommandRoomPage
              briefing={briefing}
              projectSlug={status?.active_group?.slug}
              onSelectTopic={(t) => setSelectedTopicId(t.id)}
              onRefresh={refreshData}
              onLoadSandbox={handleLoadSandbox}
              onToast={showToast}
            />
          )}

          {activeTab === 'signals' && (
            <SignalsPage
              topics={topics}
              loading={loading}
              statusFilter={statusFilter}
              onStatusFilterChange={setStatusFilter}
              sortBy={sortBy}
              onSortByChange={setSortBy}
              onSelectTopic={(t) => setSelectedTopicId(t.id)}
              onLoadSandbox={handleLoadSandbox}
            />
          )}

          {activeTab === 'discovery' && activeProject && (
            <DiscoveryPage
              key={activeProject.slug}
              project={activeProject}
              searchQuery={discoveryQueries[activeProject.slug]}
              redditOAuthConfigured={status?.reddit.oauth_configured ?? false}
              onSearch={(query) => setDiscoveryQueries((prev) => ({ ...prev, [activeProject.slug]: query }))}
              onRefreshGlobal={refreshData}
              onSyncNow={() => handleSync(activeProject.slug)}
              onOpenSettings={() => selectTab('settings')}
              onToast={showToast}
            />
          )}

          {activeTab === 'memory' && (
            <MemoryPage onRefreshGlobal={refreshData} onToast={showToast}/>
          )}

          {activeTab === 'settings' && (
            <SettingsPage
              status={status}
              onRefreshGlobal={refreshData}
              onToast={showToast}
            />
          )}
        </main>
      </div>

      <TopicDrawer
        topic={selectedTopic}
        allTopics={topics}
        onClose={() => setSelectedTopicId(null)}
        onRefresh={refreshData}
        onToast={showToast}
        notice={toastNotice}
      />

      {!selectedTopic && toastNotice}
    </div>
  );
}

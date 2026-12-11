import React, { useEffect, useState } from 'react';
import {
  KeyRound,
  Link2,
  CheckCircle2,
  AlertCircle,
  Save,
  Zap,
  ShieldOff,
  Sliders,
  Github,
  Radio,
  FolderKanban,
  Plus,
  Check,
} from 'lucide-react';
import { api } from '../api';
import type { SettingsData, SystemStatus } from '../types';

interface SettingsPageProps {
  status: SystemStatus | null;
  onRefreshGlobal: () => Promise<void>;
  onToast: (msg: string, tone?: 'ok' | 'warn' | 'err') => void;
}

export function SettingsPage({
  status,
  onRefreshGlobal,
  onToast,
}: SettingsPageProps) {
  const [form, setForm] = useState<Partial<SettingsData>>({});
  const [saving, setSaving] = useState(false);
  const [testingDS, setTestingDS] = useState(false);
  const [settingUpRooms, setSettingUpRooms] = useState(false);
  const [pushingGh, setPushingGh] = useState(false);
  const [pushingDemo, setPushingDemo] = useState(false);
  const [creatingGroup, setCreatingGroup] = useState(false);
  const [switchingGroupSlug, setSwitchingGroupSlug] = useState<string | null>(null);
  const [newGroupSlug, setNewGroupSlug] = useState('');
  const [newGroupName, setNewGroupName] = useState('');
  const [newGroupKeywords, setNewGroupKeywords] = useState('');
  const [newGroupAutoRooms, setNewGroupAutoRooms] = useState(true);
  const [dsTestResult, setDsTestResult] = useState<{
    ok: boolean;
    mode: string;
    error?: string;
  } | null>(null);

  const load = async () => {
    try {
      const s = await api.getSettings();
      setForm(s);
    } catch (e: any) {
      onToast(`读取设置失败: ${e.message}`, 'err');
    }
  };

  useEffect(() => {
    load();
  }, []);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const payload: Record<string, string> = {};
      const keys: Array<keyof SettingsData> = [
        'deepseek_api_key',
        'deepseek_base_url',
        'deepseek_model',
        'beeper_base_url',
        'beeper_access_token',
        'beeper_demo_chat_id',
        'beeper_github_feed_chat_id',
        'beeper_github_auto_push',
        'github_token',
        'reddit_client_id',
        'reddit_client_secret',
        'snooze_mention_threshold',
        'snooze_channel_threshold',
        'promotion_gate_threshold',
        'current_version_focus',
      ];
      for (const k of keys) {
        const val = form[k];
        if (typeof val === 'string' && !val.includes('••••')) {
          payload[k] = val;
        }
      }
      await api.updateSettings(payload);
      onToast('配置已热更新并即时生效（密钥仅存本地 SQLite，不进 Git）', 'ok');
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`保存失败: ${e.message}`, 'err');
    } finally {
      setSaving(false);
    }
  };

  const handleTestDeepSeek = async () => {
    setTestingDS(true);
    try {
      const res = await api.testDeepSeek();
      setDsTestResult(res);
      onToast(
        res.ok
          ? `DeepSeek 连通成功（${res.model}）`
          : `DeepSeek 未通过（已启用规则引擎兜底）：${res.error}`,
        res.ok ? 'ok' : 'warn'
      );
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`测试失败: ${e.message}`, 'err');
    } finally {
      setTestingDS(false);
    }
  };

  const handleBeeperOAuth = async () => {
    try {
      const res = await api.startBeeperOAuth();
      if (res.authorize_url) {
        window.open(res.authorize_url, '_blank', 'noopener,noreferrer');
        onToast('已跳转本机 Beeper OAuth2 PKCE 授权页面，确认授权后自动回调', 'ok');
      } else {
        onToast(res.error || 'Beeper 授权启动失败', 'warn');
      }
    } catch (e: any) {
      onToast(`Beeper 授权失败: ${e.message}`, 'err');
    }
  };

  const handleSetupBeeperRooms = async (groupSlug?: string) => {
    setSettingUpRooms(true);
    try {
      const targetSlug = groupSlug || status?.active_group?.slug || 'hypit';
      const res = await api.setupBeeperRooms({
        group_slug: targetSlug,
        push_initial_github: true,
      });
      onToast(
        res.ok
          ? `已就绪 [${targetSlug}] 两间独立 Beeper 会话（Demo Room + GitHub PR & Issues 实时频道）`
          : `${res.demo_room?.message || ''} ${res.github_feed_room?.message || ''}`.trim(),
        res.ok ? 'ok' : 'warn'
      );
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`创建独立会话失败: ${e.message}`, 'err');
    } finally {
      setSettingUpRooms(false);
    }
  };

  const handleCreateGroup = async () => {
    const rawName = newGroupName.trim();
    const rawSlug = (newGroupSlug.trim() || rawName)
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, '-')
      .replace(/^-+|-+$/g, '');
    if (!rawSlug || !rawName) {
      onToast('请填写项目组名称（如 acme）', 'warn');
      return;
    }
    setCreatingGroup(true);
    try {
      const res = await api.createProjectGroup({
        slug: rawSlug,
        name: rawName,
        query_keywords: newGroupKeywords.trim() || rawName,
        activate: true,
        setup_beeper_rooms: newGroupAutoRooms && Boolean(status?.beeper.authenticated),
      });
      onToast(
        `已创建并激活项目组 [${res.group.name}]（Beeper 标签 ${res.group.beeper_tag}）`,
        'ok'
      );
      setNewGroupSlug('');
      setNewGroupName('');
      setNewGroupKeywords('');
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`创建项目组失败: ${e.message}`, 'err');
    } finally {
      setCreatingGroup(false);
    }
  };

  const handleActivateGroup = async (slug: string) => {
    setSwitchingGroupSlug(slug);
    try {
      const res = await api.activateProjectGroup(slug);
      onToast(
        `当前项目组已切换至 [${res.active_group.name}]（${res.active_group.beeper_tag}）`,
        'ok'
      );
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`切换项目组失败: ${e.message}`, 'err');
    } finally {
      setSwitchingGroupSlug(null);
    }
  };

  const handlePushGitHubFeed = async () => {
    setPushingGh(true);
    try {
      const res = await api.pushGitHubFeedToBeeper({ limit: 8, include_sandbox: false });
      onToast(res.message, res.ok ? 'ok' : 'warn');
    } catch (e: any) {
      onToast(`推送 GitHub 频道失败: ${e.message}`, 'err');
    } finally {
      setPushingGh(false);
    }
  };

  const handlePushDemoBriefing = async () => {
    setPushingDemo(true);
    try {
      const res = await api.pushBriefingToBeeperDemo();
      onToast(res.message, res.ok ? 'ok' : 'warn');
    } catch (e: any) {
      onToast(`推送 Demo 简报失败: ${e.message}`, 'err');
    } finally {
      setPushingDemo(false);
    }
  };

  const handleFocusChat = async (chatId?: string) => {
    if (!chatId) return;
    try {
      const res = await api.focusBeeperChat(chatId);
      onToast(res.message, res.ok ? 'ok' : 'warn');
    } catch (e: any) {
      onToast(`聚焦 Beeper 会话失败: ${e.message}`, 'err');
    }
  };

  return (
    <form
      onSubmit={handleSave}
      className="min-w-0 max-w-4xl space-y-5 wrap-anywhere [&_input:not([type=checkbox])]:min-w-0 max-sm:[&_input:not([type=checkbox])]:min-h-11 max-sm:[&_input:not([type=checkbox])]:text-base max-sm:[&_button]:min-h-11"
    >
      <section className="rounded-xl border border-[#222630] bg-[#111318] p-4 sm:p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <KeyRound className="h-4 w-4 shrink-0 text-[#8A95F8]" />
            <h2 className="font-display text-sm font-semibold text-[#F0F2F7]">
              DeepSeek 大模型配置（dev_02 密钥热接入）
            </h2>
          </div>
          <button
            type="button"
            onClick={handleTestDeepSeek}
            disabled={testingDS}
            className="inline-flex items-center gap-1.5 rounded-md border border-[#30384C] bg-[#191E2A] px-3 py-1.5 text-xs font-medium text-[#E4E9F4] hover:bg-[#232A3B] disabled:opacity-50"
          >
            <Zap className="h-3.5 text-amber-300 w-3.5" />
            {testingDS ? '测试连通性...' : '测试 DeepSeek 连通性'}
          </button>
        </div>

        <p className="text-xs text-[#8A93A5]">
          支持直接在此填入 <code className="text-[#CBD1FF]">dev_02</code> 的 DeepSeek API Key 并即时生效，或在项目根目录 <code className="text-[#CBD1FF]">.env</code> 配置 <code className="text-[#CBD1FF]">dev_02=sk-...</code>。所有文本发送至 DeepSeek 前均先执行本地敏感信息脱敏；无可用 Key 时自动以确定性规则引擎兜底。
        </p>

        {dsTestResult && (
          <div
            className={`rounded-lg border px-3 py-2 text-xs flex items-center gap-2 ${
              dsTestResult.ok
                ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-200'
                : 'border-amber-500/30 bg-amber-500/10 text-amber-200'
            }`}
          >
            {dsTestResult.ok ? (
              <CheckCircle2 className="h-4 shrink-0 w-4" />
            ) : (
              <AlertCircle className="h-4 shrink-0 w-4" />
            )}
            <span>
              {dsTestResult.ok
                ? 'DeepSeek API 验证通过，当前已启用 DeepSeek 增强分流与分渠道拟稿。'
                : `当前处于规则兜底模式：${dsTestResult.error}`}
            </span>
          </div>
        )}

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <div className="md:col-span-2">
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              DeepSeek API Key (dev_02)
            </label>
            <input
              type="password"
              value={form.deepseek_api_key || ''}
              onChange={(e) => setForm({ ...form, deepseek_api_key: e.target.value })}
              placeholder="sk-..."
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7] placeholder-[#5F687B] focus:border-[#5E6AD2] focus:outline-none"
            />
          </div>
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">模型名称</label>
            <input
              value={form.deepseek_model || 'deepseek-chat'}
              onChange={(e) => setForm({ ...form, deepseek_model: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7]"
            />
          </div>
          <div className="md:col-span-3">
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              OpenAI 兼容 Base URL（默认官方 https://api.deepseek.com，也支持自定义中转网关）
            </label>
            <input
              value={form.deepseek_base_url || 'https://api.deepseek.com'}
              onChange={(e) => setForm({ ...form, deepseek_base_url: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7]"
            />
          </div>
        </div>
      </section>

      <section className="rounded-xl border border-[#222630] bg-[#111318] p-4 sm:p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <Radio className="h-4 w-4 shrink-0 text-indigo-400" />
            <h2 className="font-display text-sm font-semibold text-[#F0F2F7]">
              Beeper Desktop 本地连接（Discord + X）
            </h2>
            <span className="inline-flex items-center gap-1 rounded-full border border-zinc-700 bg-zinc-800/80 px-2 py-0.5 text-[10px] text-[#9FA8BA]">
              <ShieldOff className="h-2.5 w-2.5" />
              显式忽略 WeChat
            </span>
          </div>
          <button
            type="button"
            onClick={handleBeeperOAuth}
            className="inline-flex items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#6E7AF0]"
          >
            <Link2 className="h-3.5 w-3.5" />
            发起官方 OAuth2 PKCE 授权
          </button>
        </div>

        <div className="rounded-lg border border-[#232836] bg-[#141720] px-3.5 py-2.5 text-xs space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[#B8C1D4]">
              状态：
              {status?.beeper.authenticated
                ? `已授权（Beeper Desktop ${status.beeper.matrix_available ? '· Matrix 原生房间可用' : ''} · 已跳过 WeChat ${status.beeper.ignored_wechat_count ?? 0} 个）`
                : status?.beeper.reachable
                ? '本机 Beeper 服务在线（localhost:23373），待完成 OAuth2 PKCE 或填入 Bearer Token'
                : '未检测到本机 Beeper 服务，请确认 Beeper Desktop 正在运行'}
            </span>
          </div>
          {status?.beeper.authenticated && (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-2 pt-1">
              <div className="rounded-md border border-[#262D3D] bg-[#0F1218] px-3 py-2 flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <div className="text-[10px] font-mono uppercase tracking-wider text-indigo-300">
                    Discord Bridge
                  </div>
                  <div className="mt-0.5 text-xs text-[#E5E9F4]">
                    {status.beeper.discord_status?.note ||
                      `Discord ${status.beeper.discord_accounts ?? 0} 个账号`}
                  </div>
                </div>
                <span
                  className={`shrink-0 rounded-full px-2 py-0.5 font-mono text-[10px] border ${
                    status.beeper.discord_status?.connected
                      ? 'border-emerald-500/35 bg-emerald-500/12 text-emerald-300'
                      : 'border-zinc-700 bg-zinc-800/70 text-zinc-400'
                  }`}
                >
                  {status.beeper.discord_status?.connected ? 'LIVE' : 'OFF'}
                </span>
              </div>
              <div className="rounded-md border border-[#262D3D] bg-[#0F1218] px-3 py-2 flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <div className="text-[10px] font-mono uppercase tracking-wider text-sky-300">
                    X (Twitter) Bridge
                  </div>
                  <div className="mt-0.5 text-xs text-[#E5E9F4]">
                    {status.beeper.x_status?.note ||
                      `X ${status.beeper.x_accounts ?? 0} 个账号`}
                  </div>
                </div>
                <span
                  className={`shrink-0 rounded-full px-2 py-0.5 font-mono text-[10px] border ${
                    status.beeper.x_status?.connected
                      ? 'border-sky-500/35 bg-sky-500/12 text-sky-300'
                      : 'border-zinc-700 bg-zinc-800/70 text-zinc-400'
                  }`}
                >
                  {status.beeper.x_status?.connected ? 'LIVE' : 'OFF'}
                </span>
              </div>
            </div>
          )}
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              Beeper Client API Base URL
            </label>
            <input
              value={form.beeper_base_url || 'http://localhost:23373'}
              onChange={(e) => setForm({ ...form, beeper_base_url: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7]"
            />
          </div>
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              Beeper Bearer Access Token（与 OAuth2 PKCE 任选其一）
            </label>
            <input
              type="password"
              value={form.beeper_access_token || ''}
              onChange={(e) => setForm({ ...form, beeper_access_token: e.target.value })}
              placeholder="可选：手动粘贴 Beeper Token"
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7] placeholder-[#5F687B]"
            />
          </div>
        </div>

        {/* Dedicated Beeper Rooms: Demo Chat + GitHub PR & Issues Live Feed Chat */}
        <div className="mt-3 rounded-lg border border-[#262D3D] bg-[#0E1117] p-3 sm:p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0">
              <div className="text-xs font-semibold text-[#EDF0F6]">
                独立 Beeper 专属会话（[{status?.active_group?.name || 'hypit'}] Demo Room + GitHub PR &amp; Issues）
              </div>
              <p className="mt-0.5 text-[11px] text-[#7D879B]">
                按当前项目分组自动命名并挂载 Matrix 分组标签 <code className="text-[#B7C0FF]">{status?.active_group?.beeper_tag || 'u.hypit'}</code>，彻底隔离外部真实 Discord / X 群聊。
              </p>
            </div>
            <button
              type="button"
              onClick={() => handleSetupBeeperRooms()}
              disabled={settingUpRooms}
              className="inline-flex max-w-full items-center gap-1.5 rounded-md border border-indigo-500/40 bg-indigo-500/15 px-3 py-1.5 text-left text-xs font-medium text-indigo-200 hover:bg-indigo-500/25 disabled:opacity-50"
            >
              {settingUpRooms ? '创建/同步中...' : `同步 [${status?.active_group?.name || 'hypit'}] 专属会话`}
            </button>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-x-2">
                <label htmlFor="beeper-demo-room-id" className="text-[11px] font-medium text-[#98A1B4]">独立 Demo 会话 ID</label>
                <div className="flex min-w-0 flex-wrap items-center gap-x-2">
                  {form.beeper_demo_chat_id && (
                    <button
                      type="button"
                      onClick={() => handleFocusChat(form.beeper_demo_chat_id)}
                      className="text-[11px] text-[#8E9AF8] hover:underline"
                    >
                      在 Beeper 打开
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={handlePushDemoBriefing}
                    disabled={pushingDemo || !form.beeper_demo_chat_id}
                    className="text-[11px] text-emerald-300 hover:underline disabled:opacity-40"
                  >
                    {pushingDemo ? '推送中...' : '推送今日简报'}
                  </button>
                </div>
              </div>
              <input
                id="beeper-demo-room-id"
                value={form.beeper_demo_chat_id || ''}
                onChange={(e) => setForm({ ...form, beeper_demo_chat_id: e.target.value })}
                placeholder="点击上方按钮自动创建 [hypit] Demo Room"
                className="w-full rounded-md border border-[#282E3C] bg-[#0B0D12] px-3 py-2 font-mono text-[11px] text-[#EDF0F7] placeholder-[#5F687B]"
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-x-2">
                <label htmlFor="beeper-github-room-id" className="text-[11px] font-medium text-[#98A1B4]">GitHub PR &amp; Issues 实时频道 ID</label>
                <div className="flex min-w-0 flex-wrap items-center gap-x-2">
                  {form.beeper_github_feed_chat_id && (
                    <button
                      type="button"
                      onClick={() => handleFocusChat(form.beeper_github_feed_chat_id)}
                      className="text-[11px] text-[#8E9AF8] hover:underline"
                    >
                      在 Beeper 打开
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={handlePushGitHubFeed}
                    disabled={pushingGh || !form.beeper_github_feed_chat_id}
                    className="text-[11px] text-emerald-300 hover:underline disabled:opacity-40"
                  >
                    {pushingGh ? '推送中...' : '立即推送 GitHub 信号'}
                  </button>
                </div>
              </div>
              <input
                id="beeper-github-room-id"
                value={form.beeper_github_feed_chat_id || ''}
                onChange={(e) => setForm({ ...form, beeper_github_feed_chat_id: e.target.value })}
                placeholder="点击上方按钮自动创建 [hypit] GitHub PR & Issues"
                className="w-full rounded-md border border-[#282E3C] bg-[#0B0D12] px-3 py-2 font-mono text-[11px] text-[#EDF0F7] placeholder-[#5F687B]"
              />
            </div>
          </div>
          <label className="inline-flex min-h-11 items-start gap-2 text-[11px] text-[#A2ACBF] cursor-pointer sm:min-h-0 sm:items-center">
            <input
              type="checkbox"
              checked={(form.beeper_github_auto_push || 'true') === 'true'}
              onChange={(e) =>
                setForm({ ...form, beeper_github_auto_push: e.target.checked ? 'true' : 'false' })
              }
              className="mt-0.5 shrink-0 rounded border-[#30384C] bg-[#0D0F14] sm:mt-0"
            />
            每次同步 GitHub 仓库后自动将新过滤的 Issue / PR 卡片实时推送至 Beeper 专属频道（自动去重）
          </label>
        </div>

        {/* Project Groups: hypit + extensible multi-project support */}
        <div className="mt-3 rounded-lg border border-[#262D3D] bg-[#0E1117] p-3 sm:p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <FolderKanban className="h-4 w-4 shrink-0 text-[#8E9AF8]" />
              <div className="min-w-0">
                <div className="text-xs font-semibold text-[#EDF0F6]">
                  多项目分组管理（当前：[{status?.active_group?.name || 'hypit'}]）
                </div>
                <p className="text-[11px] text-[#7D879B]">
                  为 hypit 及未来其他项目分配独立的 Beeper 房间命名（<code className="text-[#B7C0FF]">[group] Demo Room</code> / <code className="text-[#B7C0FF]">[group] GitHub PR &amp; Issues</code>）与 Matrix 标签（<code className="text-[#B7C0FF]">u.&lt;slug&gt;</code>）。
                </p>
              </div>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
            {(status?.project_groups || []).map((grp) => {
              const isAct = Boolean(grp.is_active);
              return (
                <div
                  key={grp.slug}
                  className={`flex min-w-0 flex-col items-start justify-between gap-2.5 rounded-lg border p-3 sm:flex-row ${
                    isAct
                      ? 'border-[#5E6AD2]/60 bg-[#5E6AD2]/10'
                      : 'border-[#232836] bg-[#13161E]'
                  }`}
                >
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-mono text-xs font-semibold text-[#F0F3FA]">
                        [{grp.name}]
                      </span>
                      <span className="rounded bg-[#1B2030] px-1.5 py-0.5 font-mono text-[10px] text-[#9EA8C2]">
                        {grp.beeper_tag}
                      </span>
                      {isAct && (
                        <span className="rounded-full bg-emerald-500/15 border border-emerald-500/35 px-1.5 py-0.5 text-[10px] text-emerald-300">
                          当前生效
                        </span>
                      )}
                    </div>
                    <div className="text-[11px] text-[#8B94A8] sm:truncate">
                      关键词：{grp.query_keywords || grp.name}
                    </div>
                    <div className="font-mono text-[10px] text-[#6D768A]">
                      Demo: {grp.demo_chat_id ? '已绑定' : '未创建'} · GitHub Feed:{' '}
                      {grp.github_feed_chat_id ? '已绑定' : '未创建'}
                    </div>
                  </div>
                  <div className="flex flex-col items-end gap-1 shrink-0">
                    {!isAct ? (
                      <button
                        type="button"
                        disabled={switchingGroupSlug === grp.slug}
                        onClick={() => handleActivateGroup(grp.slug)}
                        className="inline-flex items-center gap-1 rounded border border-[#323A4E] bg-[#191E2A] px-2 py-1 text-[11px] text-[#DCE2F0] hover:border-[#5E6AD2]"
                      >
                        <Check className="h-3 w-3" />
                        切换使用
                      </button>
                    ) : (
                      <button
                        type="button"
                        disabled={settingUpRooms}
                        onClick={() => handleSetupBeeperRooms(grp.slug)}
                        className="rounded border border-indigo-500/35 bg-indigo-500/15 px-2 py-1 text-[10px] text-indigo-200 hover:bg-indigo-500/25"
                      >
                        同步 Beeper 房间
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>

          <div className="pt-2 border-t border-[#1D2230] grid grid-cols-1 md:grid-cols-12 gap-2 items-end">
            <div className="md:col-span-3">
              <label className="block text-[10px] text-[#8A93A5] mb-1">新项目组名称</label>
              <input
                value={newGroupName}
                onChange={(e) => {
                  setNewGroupName(e.target.value);
                  if (!newGroupSlug) {
                    setNewGroupSlug(
                      e.target.value
                        .toLowerCase()
                        .replace(/[^a-z0-9_-]+/g, '-')
                        .replace(/^-+|-+$/g, '')
                    );
                  }
                }}
                placeholder="如：openclaw / acme"
                className="w-full rounded border border-[#282E3C] bg-[#0B0D12] px-2.5 py-1.5 text-xs text-[#EDF0F7] placeholder-[#5F687B]"
              />
            </div>
            <div className="md:col-span-2">
              <label className="block text-[10px] text-[#8A93A5] mb-1">Slug</label>
              <input
                value={newGroupSlug}
                onChange={(e) => setNewGroupSlug(e.target.value)}
                placeholder="acme"
                className="w-full rounded border border-[#282E3C] bg-[#0B0D12] px-2.5 py-1.5 font-mono text-xs text-[#EDF0F7] placeholder-[#5F687B]"
              />
            </div>
            <div className="md:col-span-4">
              <label className="block text-[10px] text-[#8A93A5] mb-1">生态扫描关键词</label>
              <input
                value={newGroupKeywords}
                onChange={(e) => setNewGroupKeywords(e.target.value)}
                placeholder="项目名, 核心术语"
                className="w-full rounded border border-[#282E3C] bg-[#0B0D12] px-2.5 py-1.5 text-xs text-[#EDF0F7] placeholder-[#5F687B]"
              />
            </div>
            <div className="md:col-span-3 flex items-center justify-end gap-2">
              <button
                type="button"
                disabled={creatingGroup}
                onClick={handleCreateGroup}
                className="w-full inline-flex items-center justify-center gap-1 rounded-md bg-[#242B3D] border border-[#36405A] px-2.5 py-1.5 text-xs font-medium text-[#E8ECF6] hover:border-[#5E6AD2] hover:bg-[#5E6AD2]/20 disabled:opacity-50"
              >
                <Plus className="h-3.5 w-3.5" />
                {creatingGroup ? '创建中...' : '新增项目组'}
              </button>
            </div>
            <label className="inline-flex min-h-11 items-start gap-2 text-[11px] text-[#909AAF] cursor-pointer sm:min-h-0 sm:items-center md:col-span-12">
              <input
                type="checkbox"
                checked={newGroupAutoRooms}
                onChange={(e) => setNewGroupAutoRooms(e.target.checked)}
                className="mt-0.5 shrink-0 rounded border-[#30384C] bg-[#0D0F14] sm:mt-0"
              />
              创建项目组时自动在 Beeper 中建立对应的 [group] Demo Room 与 [group] GitHub PR &amp; Issues 并打上 Matrix 标签
            </label>
          </div>
        </div>
      </section>

      <section className="rounded-xl border border-[#222630] bg-[#111318] p-4 sm:p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Github className="h-4 text-emerald-400 w-4" />
          <h2 className="font-display text-sm font-semibold text-[#F0F2F7]">
            GitHub &amp; Reddit 数据源凭证
          </h2>
        </div>

        <div className="rounded-lg border border-[#232836] bg-[#141720] px-3.5 py-2.5 text-xs text-[#B8C1D4]">
          GitHub 凭证状态：
          {status?.github.authenticated
            ? `已自动复用本机认证（用户 ${status.github.user || 'authenticated'} · 来源 ${
                status.github.source || 'gh CLI'
              }）`
            : '未检测到 gh CLI 登录，可在此填入 GitHub Personal Access Token'}
        </div>

        {status && (
          <p className="text-xs text-[#B8C1D4]">
            {status.reddit.oauth_configured
              ? '已保存 Reddit OAuth 凭据。'
              : 'Reddit 搜索和同步需要已获批准的 OAuth 应用。请填写 Client ID 和 Client Secret。'}
          </p>
        )}

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              GitHub Token（留空自动用 gh CLI）
            </label>
            <input
              type="password"
              value={form.github_token || ''}
              onChange={(e) => setForm({ ...form, github_token: e.target.value })}
              placeholder="ghp_..."
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7] placeholder-[#5F687B]"
            />
          </div>
          <div>
            <label htmlFor="reddit-client-id" className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              Reddit Client ID
            </label>
            <input
              id="reddit-client-id"
              value={form.reddit_client_id || ''}
              onChange={(e) => setForm({ ...form, reddit_client_id: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7] placeholder-[#5F687B]"
            />
          </div>
          <div>
            <label htmlFor="reddit-client-secret" className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              Reddit Client Secret
            </label>
            <input
              id="reddit-client-secret"
              type="password"
              value={form.reddit_client_secret || ''}
              onChange={(e) => setForm({ ...form, reddit_client_secret: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7] placeholder-[#5F687B]"
            />
          </div>
        </div>
      </section>

      <section className="rounded-xl border border-[#222630] bg-[#111318] p-4 sm:p-5 space-y-4">
        <div className="flex items-center gap-2">
          <Sliders className="h-4 text-amber-400 w-4" />
          <h2 className="font-display text-sm font-semibold text-[#F0F2F7]">
            阈值唤醒 &amp; 规则晋升门槛参数
          </h2>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              休眠唤醒：新增独立人数阈值
            </label>
            <input
              type="number"
              min={1}
              value={form.snooze_mention_threshold || '2'}
              onChange={(e) => setForm({ ...form, snooze_mention_threshold: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7]"
            />
          </div>
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              休眠唤醒：扩散渠道数阈值
            </label>
            <input
              type="number"
              min={1}
              value={form.snooze_channel_threshold || '2'}
              onChange={(e) => setForm({ ...form, snooze_channel_threshold: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7]"
            />
          </div>
          <div>
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              规则晋升门槛（同类纠偏次数）
            </label>
            <input
              type="number"
              min={1}
              value={form.promotion_gate_threshold || '2'}
              onChange={(e) => setForm({ ...form, promotion_gate_threshold: e.target.value })}
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 font-mono text-xs text-[#EDF0F7]"
            />
          </div>
          <div className="md:col-span-3">
            <label className="block text-[11px] font-medium text-[#98A1B4] mb-1">
              当前版本核心焦点（写入 Semantic Memory，辅助上下文对齐）
            </label>
            <input
              value={form.current_version_focus || ''}
              onChange={(e) => setForm({ ...form, current_version_focus: e.target.value })}
              placeholder="例如：v0.9 稳定 SVML 字幕对齐与本地 Worker 渲染性能"
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-2 text-xs text-[#EDF0F7]"
            />
          </div>
        </div>
      </section>

      <div className="flex justify-end">
        <button
          type="submit"
          disabled={saving}
          className="inline-flex w-full items-center justify-center gap-2 rounded-md bg-[#5E6AD2] px-4 py-2 text-xs font-semibold text-white hover:bg-[#6E7AF0] disabled:opacity-50 transition sm:w-auto"
        >
          <Save className="h-3.5 w-3.5" />
          {saving ? '保存中...' : '保存并即时生效'}
        </button>
      </div>
    </form>
  );
}

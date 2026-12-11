import React, { useEffect, useId, useRef, useState } from 'react';
import {
  X,
  Check,
  Clock,
  Ban,
  HelpCircle,
  Sparkles,
  ExternalLink,
  Copy,
  Send,
  Split,
  Merge,
  Zap,
  ShieldCheck,
  AlertTriangle,
  Star,
} from 'lucide-react';
import { api } from '../api';
import type { DraftItem, Topic } from '../types';
import { ChannelBadge, ModuleTag, StatusPill, formatShortTime } from './Badges';

interface TopicDrawerProps {
  topic: Topic | null;
  allTopics: Topic[];
  onClose: () => void;
  onRefresh: () => Promise<void>;
  onToast: (msg: string, tone?: 'ok' | 'warn' | 'err') => void;
  notice?: React.ReactNode;
}

const CHANNEL_OPTIONS = [
  { id: 'discord', label: 'Discord (社区感)' },
  { id: 'x', label: 'X (简短网感)' },
  { id: 'github', label: 'GitHub (严谨技术)' },
  { id: 'reddit', label: 'Reddit (坦诚干货)' },
];

export function TopicDrawer({
  topic,
  allTopics,
  onClose,
  onRefresh,
  onToast,
  notice,
}: TopicDrawerProps) {
  const [channel, setChannel] = useState('discord');
  const [reason, setReason] = useState('');
  const [pushToBeeper, setPushToBeeper] = useState(false);
  const [busy, setBusy] = useState(false);
  const [latestDraft, setLatestDraft] = useState<DraftItem | null>(null);
  const [draftText, setDraftText] = useState('');
  const [mergeTargetId, setMergeTargetId] = useState<string>('');
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeButtonRef = useRef<HTMLButtonElement>(null);
  const id = useId();
  const isOpen = topic !== null;

  useEffect(() => {
    if (!topic) return;
    const firstSource = topic.quotes?.[0]?.source_type || 'discord';
    if (firstSource.startsWith('github')) setChannel('github');
    else if (firstSource === 'x') setChannel('x');
    else if (firstSource === 'reddit') setChannel('reddit');
    else setChannel('discord');
    setReason('');
    setLatestDraft(null);
    setDraftText('');
    setMergeTargetId('');
  }, [topic?.id]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!isOpen || !dialog) return;
    const opener = document.activeElement;
    const documentStyle = document.documentElement.style;
    const previousOverflow = documentStyle.overflow;
    dialog.showModal();
    documentStyle.overflow = 'hidden';
    closeButtonRef.current?.focus({ preventScroll: true });
    return () => {
      dialog.close();
      documentStyle.overflow = previousOverflow;
      if (opener instanceof HTMLElement && opener.isConnected) {
        opener.focus({ preventScroll: true });
      }
    };
  }, [isOpen]);

  if (!topic) return null;

  const dims = topic.dimensions;
  const beeperQuote = topic.quotes?.find(
    (q) => (q.source_type === 'discord' || q.source_type === 'x') && q.chat_id
  );

  const handleAction = async (actionType: 'adopt' | 'snooze' | 'decline' | 'clarify') => {
    setBusy(true);
    try {
      const res = await api.actOnTopic(topic.id, {
        action_type: actionType,
        channel,
        reason,
        push_to_beeper: pushToBeeper,
      });
      setLatestDraft(res.draft);
      setDraftText(res.draft.content);
      onToast(
        `已完成「${actionType}」并生成 ${channel.toUpperCase()} 拟稿（${res.draft.beeper_push_status}）`,
        'ok'
      );
      await onRefresh();
    } catch (e: any) {
      onToast(`操作失败: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const handleSimulateSpike = async () => {
    setBusy(true);
    try {
      const res = await api.simulateSpike(topic.id);
      onToast(
        res.resurface_note || `已注入跨渠道独立复现样本，当前状态：${res.status}`,
        'ok'
      );
      await onRefresh();
    } catch (e: any) {
      onToast(`唤醒模拟失败: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const handleSplit = async () => {
    setBusy(true);
    try {
      const res = await api.splitTopic(topic.id);
      onToast(`已拆分为议题 #${res.original_topic_id} 与新议题 #${res.new_topic_id}`, 'ok');
      await onRefresh();
    } catch (e: any) {
      onToast(`拆分失败: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const handleMerge = async () => {
    if (!mergeTargetId) return;
    setBusy(true);
    try {
      await api.mergeTopics(Number(mergeTargetId), topic.id);
      onToast(`已将议题 #${topic.id} 合并至 #${mergeTargetId}`, 'ok');
      await onRefresh();
      onClose();
    } catch (e: any) {
      onToast(`合并失败: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const handlePushEditedDraft = async () => {
    if (!beeperQuote?.chat_id || !draftText.trim()) {
      onToast('当前议题没有关联可写入的 Beeper chatID（仅真实 Beeper 会话可直写草稿）', 'warn');
      return;
    }
    setBusy(true);
    try {
      const res = await api.beeperPushDraft(beeperQuote.chat_id, draftText);
      onToast(res.message || '已写入 Beeper 原生草稿箱', res.ok ? 'ok' : 'warn');
    } catch (e: any) {
      onToast(`写入草稿失败: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const dimensionRows = [
    dims?.evidence_completeness,
    dims?.independent_reach,
    dims?.actionability_layer,
    dims?.objective_identity,
    dims?.existing_asset_collision,
    dims?.pr_diff_fingerprint,
    dims?.temporal_rhythm,
  ].filter(Boolean);

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={`${id}-title`}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      className="fixed inset-0 m-0 h-dvh max-h-none w-full max-w-none flex-col justify-end overflow-hidden bg-transparent p-0 pt-[max(0.75rem,env(safe-area-inset-top))] text-[#E6E8EC] backdrop:bg-black/55 backdrop:backdrop-blur-[1px] open:flex sm:flex-row sm:pt-0"
    >
      <div className="absolute inset-0" aria-hidden="true" onClick={onClose} />
      <aside className="relative z-10 flex h-full min-h-0 w-full max-w-[680px] flex-col rounded-t-xl border-t border-[#262B36] bg-[#101216] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)] shadow-2xl sm:rounded-none sm:border-l sm:border-t-0 sm:px-0 sm:motion-safe:animate-[slideInRight_160ms_cubic-bezier(0.16,1,0.3,1)]">
        {/* Header */}
        <div className="flex shrink-0 items-start justify-between gap-3 border-b border-[#222630] px-4 py-3 sm:gap-4 sm:px-6 sm:py-4">
          <div className="max-h-[24dvh] min-w-0 overflow-y-auto [overflow-wrap:anywhere] sm:max-h-none sm:overflow-visible">
            <div className="mb-1.5 flex flex-wrap items-center gap-2">
              <span className="font-mono text-xs text-[#6E7787]">TOPIC #{topic.id}</span>
              <StatusPill status={topic.status}/>
              <ModuleTag module={topic.module}/>
              {topic.linked_pr_numbers?.map((pr) => (
                <span
                  key={pr}
                  className="font-mono text-[11px] px-1.5 py-0.5 rounded bg-emerald-500/12 text-emerald-300 border border-emerald-500/25"
                >
                  PR #{pr}
                </span>
              ))}
            </div>
            <h2 id={`${id}-title`} className="text-[17px] font-semibold leading-snug text-[#F2F4F8]">
              {topic.title}
            </h2>
          </div>
          <button
            ref={closeButtonRef}
            onClick={onClose}
            className="grid size-11 shrink-0 place-items-center rounded-md text-[#8891A3] transition hover:bg-[#1D212A] hover:text-white focus-visible:outline-2 focus-visible:outline-[#8A95F8] sm:size-7"
            aria-label="关闭抽屉"
          >
            <X className="size-5 sm:size-4" />
          </button>
        </div>

        {/* Scrollable body */}
        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto overscroll-contain px-4 pt-4 pb-[calc(1.25rem+env(safe-area-inset-bottom))] [overflow-wrap:anywhere] sm:space-y-6 sm:px-6 sm:py-5">
          {/* Resurface or Snooze banner */}
          {topic.status === 'resurfaced' && topic.resurface_note && (
            <div className="rounded-lg border border-amber-500/35 bg-amber-500/10 px-4 py-3 text-xs text-amber-200 flex items-start gap-2.5">
              <Zap className="h-4 mt-0.5 shrink-0 text-amber-300 w-4" />
              <div className="min-w-0">
                <div className="font-semibold text-amber-200">休眠阈值触发 · 自动重浮</div>
                <div className="mt-0.5 text-amber-200/85">{topic.resurface_note}</div>
              </div>
            </div>
          )}

          {topic.status === 'snoozed' && (
            <div className="flex flex-col items-start justify-between gap-3 rounded-lg border border-slate-600/40 bg-slate-800/30 px-4 py-3 text-xs text-slate-200 sm:flex-row sm:items-center">
              <div className="min-w-0">
                <div className="font-medium">已休眠：{topic.snooze_reason || '暂缓观察'}</div>
                <div className="text-slate-400 mt-0.5">
                  自动唤醒截止：{formatShortTime(topic.snooze_until)}（或新独立用户增长达到阈值立即重浮）
                </div>
              </div>
              <button
                disabled={busy}
                onClick={handleSimulateSpike}
                className="inline-flex min-h-11 shrink-0 items-center gap-1.5 rounded-md border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-200 transition hover:bg-amber-500/25 disabled:opacity-50 sm:min-h-0"
              >
                <Zap className="h-3.5 w-3.5" />
                模拟跨渠道爆发唤醒
              </button>
            </div>
          )}

          {/* 7 Objective Dimensions (Zero Black-Box Score) */}
          <section>
            <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-[#8C95A6]">
                7 项客观事实维度（无主观打分 · 拍板权归主理人）
              </h3>
              {dims?.independent_reach?.single_user_crosspost && (
                <span className="inline-flex items-center gap-1 rounded px-2 py-0.5 text-[11px] bg-amber-500/15 text-amber-300 border border-amber-500/30">
                  <AlertTriangle className="h-3 w-3" />
                  单人跨渠道防刷屏去重
                </span>
              )}
            </div>
            <div className="rounded-lg border border-[#222630] bg-[#14171D] divide-y divide-[#1E222B]">
              {dimensionRows.map((d, idx) => (
                <div key={idx} className="grid grid-cols-1 gap-1 px-3.5 py-2.5 text-xs sm:grid-cols-[132px_minmax(0,1fr)] sm:gap-3">
                  <span className="font-medium text-[#8B93A5]">{d.label}</span>
                  <span className="text-[#E5E8EF] leading-relaxed">{d.value}</span>
                </div>
              ))}
            </div>
          </section>

          {/* One-Click Decision + Channel-Adapted Safe-by-Default Draft */}
          <section className="rounded-lg border border-[#252A36] bg-[#13161C] p-4 space-y-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Sparkles className="h-3.5 text-[#8A95F8] w-3.5" />
                <h3 className="text-xs font-semibold text-[#E8EBF2]">一键表态 & 分渠道安全拟稿</h3>
              </div>
              <span className="inline-flex items-center gap-1 text-[11px] text-emerald-300/90">
                <ShieldCheck className="h-3.5 w-3.5" />
                Safe-by-Default · 绝不自动发送
              </span>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div>
                <label htmlFor={`${id}-channel`} className="mb-1 block text-[11px] text-[#838C9E]">目标拟稿渠道语境</label>
                <select
                  id={`${id}-channel`}
                  value={channel}
                  onChange={(e) => setChannel(e.target.value)}
                  className="min-h-11 w-full rounded-md border border-[#2A303E] bg-[#0E1015] px-2.5 py-1.5 text-base text-[#E7EAF0] focus:border-[#5E6AD2] focus:outline-none sm:min-h-0 sm:text-xs"
                >
                  {CHANNEL_OPTIONS.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.label}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor={`${id}-reason`} className="mb-1 block text-[11px] text-[#838C9E]">补充理由 / 排期备注（可选）</label>
                <input
                  id={`${id}-reason`}
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="例如：纳入 v0.9.1 / 暂不考虑 GUI 时间轴"
                  className="min-h-11 w-full rounded-md border border-[#2A303E] bg-[#0E1015] px-2.5 py-1.5 text-base text-[#E7EAF0] placeholder-[#5B6374] focus:border-[#5E6AD2] focus:outline-none sm:min-h-0 sm:text-xs"
                />
              </div>
            </div>

            <label className="flex min-h-11 cursor-pointer items-center gap-2 text-xs text-[#A3ACBE] select-none sm:min-h-0">
              <input
                type="checkbox"
                checked={pushToBeeper}
                onChange={(e) => setPushToBeeper(e.target.checked)}
                className="shrink-0 rounded border-[#333A4A] bg-[#0E1015] accent-[#5E6AD2]"
              />
              <span>
                表态后同时写入 Beeper 原生草稿箱（`PATCH /v1/chats/&#123;chatID&#125;` Draft-in-Place）
              </span>
            </label>

            <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 pt-1">
              <button
                disabled={busy}
                onClick={() => handleAction('adopt')}
                className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-md border border-emerald-500/35 bg-emerald-500/12 px-3 py-2 text-xs font-medium text-emerald-200 transition hover:bg-emerald-500/22 disabled:opacity-50 sm:min-h-0"
              >
                <Check className="h-3.5 w-3.5" />
                采纳
              </button>
              <button
                disabled={busy}
                onClick={() => handleAction('snooze')}
                className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-md border border-slate-500/35 bg-slate-500/12 px-3 py-2 text-xs font-medium text-slate-200 transition hover:bg-slate-500/22 disabled:opacity-50 sm:min-h-0"
              >
                <Clock className="h-3.5 w-3.5" />
                暂缓休眠
              </button>
              <button
                disabled={busy}
                onClick={() => handleAction('decline')}
                className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-md border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs font-medium text-rose-200 transition hover:bg-rose-500/20 disabled:opacity-50 sm:min-h-0"
              >
                <Ban className="h-3.5 w-3.5" />
                婉拒
              </button>
              <button
                disabled={busy}
                onClick={() => handleAction('clarify')}
                className="inline-flex min-h-11 items-center justify-center gap-1.5 rounded-md border border-[#5E6AD2]/40 bg-[#5E6AD2]/15 px-3 py-2 text-xs font-medium text-[#C2C9FF] transition hover:bg-[#5E6AD2]/25 disabled:opacity-50 sm:min-h-0"
              >
                <HelpCircle className="h-3.5 w-3.5" />
                追问细节
              </button>
            </div>

            {latestDraft && (
              <div className="mt-3 rounded-md border border-[#2C3344] bg-[#0D0F14] p-3 space-y-2">
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                  <span className="font-mono text-[#9BA4B7]">
                    DRAFT · {latestDraft.channel.toUpperCase()} · {latestDraft.action_type}
                  </span>
                  <span className="text-emerald-300/90">{latestDraft.beeper_push_status}</span>
                </div>
                <textarea
                  aria-label="编辑拟稿"
                  value={draftText}
                  onChange={(e) => setDraftText(e.target.value)}
                  rows={4}
                  className="w-full rounded border border-[#242A38] bg-[#12151C] p-2.5 text-base leading-relaxed text-[#EBEEF4] focus:border-[#5E6AD2] focus:outline-none sm:text-xs"
                />
                <div className="flex flex-wrap items-center justify-end gap-2">
                  <button
                    onClick={() => {
                      navigator.clipboard?.writeText(draftText);
                      onToast('已复制草稿到剪贴板', 'ok');
                    }}
                    className="inline-flex min-h-11 items-center gap-1.5 rounded border border-[#2D3342] bg-[#171B24] px-2.5 py-1 text-[11px] text-[#CBD2E0] hover:bg-[#202634] sm:min-h-0"
                  >
                    <Copy className="h-3 w-3" />
                    复制草稿
                  </button>
                  {beeperQuote?.chat_id && (
                    <button
                      disabled={busy}
                      onClick={handlePushEditedDraft}
                      className="inline-flex min-h-11 items-center gap-1.5 rounded border border-[#5E6AD2]/45 bg-[#5E6AD2]/20 px-2.5 py-1 text-[11px] text-[#D3D8FF] hover:bg-[#5E6AD2]/30 sm:min-h-0"
                    >
                      <Send className="h-3 w-3" />
                      写入 Beeper 草稿箱
                    </button>
                  )}
                </div>
              </div>
            )}
          </section>

          {/* Cross-Channel Original Quotes */}
          <section>
            <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-[#8C95A6]">
                跨渠道原始原话（共 {topic.quotes?.length || 0} 条 · One-ID 去重后 {topic.unique_users} 位独立用户）
              </h3>
              {topic.quotes && topic.quotes.length >= 2 && (
                <button
                  disabled={busy}
                  onClick={handleSplit}
                  className="inline-flex min-h-11 items-center gap-1 rounded border border-[#2A303E] bg-[#161922] px-2 py-1 text-[11px] text-[#A4ADBF] hover:bg-[#1E2330] hover:text-white sm:min-h-0"
                >
                  <Split className="h-3 w-3" />
                  拆分最新一条
                </button>
              )}
            </div>

            <div className="space-y-2.5">
              {topic.quotes?.map((q) => (
                <div
                  key={q.id}
                  className="rounded-lg border border-[#222630] bg-[#14171D] p-3.5 space-y-2"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <ChannelBadge source={q.source_type}/>
                      <span className="text-xs font-medium text-[#E4E7EE]">{q.author_display}</span>
                      <span className="font-mono text-[11px] text-[#6D7688]">{q.author_handle}</span>
                      {q.is_priority_watch && (
                        <span className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] bg-amber-500/15 text-amber-300 border border-amber-500/30">
                          <Star className="h-2.5 w-2.5" />
                          重点关注
                        </span>
                      )}
                    </div>
                    <div className="flex min-w-0 flex-wrap items-center gap-2 text-[11px] text-[#788296]">
                      <span>{q.channel_name}</span>
                      <span>·</span>
                      <span className="font-mono">{formatShortTime(q.created_at)}</span>
                      {q.url && (
                        <a
                          href={q.url}
                          target="_blank"
                          rel="noreferrer"
                          className="inline-flex min-h-11 items-center gap-0.5 text-[#8E9AF8] hover:underline sm:min-h-0"
                        >
                          原文 <ExternalLink className="h-3 w-3" />
                        </a>
                      )}
                    </div>
                  </div>
                  {q.title && (
                    <div className="text-xs font-medium text-[#D6DBE6]">{q.title}</div>
                  )}
                  <p className="text-xs leading-relaxed text-[#AEB6C7] whitespace-pre-wrap">
                    {q.content}
                  </p>
                  {q.metadata?.pr_number && (
                    <div className="rounded border border-emerald-500/20 bg-emerald-500/5 px-2.5 py-1.5 font-mono text-[11px] text-emerald-300/90">
                      PR #{q.metadata.pr_number} · 改动 {q.metadata.changed_files ?? '?'} 文件 (+{q.metadata.additions ?? 0} / -{q.metadata.deletions ?? 0})
                      {Array.isArray(q.metadata.files) && q.metadata.files.length > 0
                        ? ` · ${q.metadata.files.slice(0, 3).join(', ')}`
                        : ''}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </section>

          {/* Manual merge correction */}
          {allTopics.filter((t) => t.id !== topic.id).length > 0 && (
            <section className="rounded-lg border border-[#222630] bg-[#12151B] p-3.5 flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-[#8D96A8]">误判合并纠偏：将当前议题并入其他议题</span>
              <div className="flex w-full min-w-0 items-center gap-2 sm:w-auto">
                <select
                  aria-label="选择合并目标议题"
                  value={mergeTargetId}
                  onChange={(e) => setMergeTargetId(e.target.value)}
                  className="min-h-11 min-w-0 flex-1 rounded border border-[#2B3140] bg-[#0D0F13] px-2 py-1 text-base text-[#DDE2EC] sm:min-h-0 sm:max-w-[240px] sm:text-xs"
                >
                  <option value="">选择目标议题...</option>
                  {allTopics
                    .filter((t) => t.id !== topic.id)
                    .map((t) => (
                      <option key={t.id} value={t.id}>
                        #{t.id} {t.title.slice(0, 36)}
                      </option>
                    ))}
                </select>
                <button
                  disabled={!mergeTargetId || busy}
                  onClick={handleMerge}
                  className="inline-flex min-h-11 shrink-0 items-center gap-1 rounded border border-[#30384A] bg-[#1A1F2B] px-2.5 py-1 text-xs text-[#D5DCEA] hover:bg-[#232A3A] disabled:opacity-40 sm:min-h-0"
                >
                  <Merge className="h-3 w-3" />
                  合并
                </button>
              </div>
            </section>
          )}
        </div>
      </aside>
      {notice}
    </dialog>
  );
}

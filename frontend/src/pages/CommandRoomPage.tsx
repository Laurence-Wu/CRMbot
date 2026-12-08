import React, { useEffect, useRef, useState } from 'react';
import {
  Terminal,
  ShieldAlert,
  Sparkles,
  CheckCircle2,
  Trash2,
  HelpCircle,
  Send,
  ArrowUpRight,
  Archive,
  VolumeX,
  ChevronRight,
  Layers,
  Flame,
} from 'lucide-react';
import { api } from '../api';
import type { BriefingData, CommandHistoryItem, Topic } from '../types';
import { ChannelBadge, ModuleTag, StatusPill, formatShortTime } from '../components/Badges';

interface CommandRoomPageProps {
  briefing: BriefingData | null;
  onSelectTopic: (topic: Topic) => void;
  onRefresh: () => Promise<void>;
  onLoadSandbox: () => Promise<void>;
  onToast: (msg: string, tone?: 'ok' | 'warn' | 'err') => void;
}

const QUICK_COMMANDS = [
  {
    label: '立规矩：拦截时间轴 GUI',
    text: '以后凡是提拖拽时间轴或桌面剪辑器的直接拦截',
  },
  {
    label: '设为重点关注',
    text: '把 @mayachen_ai 设为重点关注',
  },
  {
    label: '影响面预演 Pre-Flight',
    text: '如果我改掉 SVML 语法报错，过去在 Discord/X/Reddit/GitHub 谁吐槽或依赖过？',
  },
  {
    label: '闭环回响 Close Loop',
    text: 'PR #514 修好了，当初在 Discord 和 X 提过的人有哪些？',
  },
];

export function CommandRoomPage({
  briefing,
  onSelectTopic,
  onRefresh,
  onLoadSandbox,
  onToast,
}: CommandRoomPageProps) {
  const [history, setHistory] = useState<CommandHistoryItem[]>([]);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [busySpotId, setBusySpotId] = useState<number | null>(null);
  const [showNoise, setShowNoise] = useState(false);
  const [showFaq, setShowFaq] = useState(false);
  const endRef = useRef<HTMLDivElement | null>(null);

  const loadHistory = async () => {
    try {
      const h = await api.getCommandHistory();
      setHistory(h);
    } catch {
      // ignore initial
    }
  };

  useEffect(() => {
    loadHistory();
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [history.length]);

  const handleSend = async (customText?: string) => {
    const msg = (customText ?? input).trim();
    if (!msg || sending) return;
    setSending(true);
    if (!customText) setInput('');
    try {
      const res = await api.sendCommand(msg);
      await loadHistory();
      await onRefresh();
      onToast(`司令部指令已执行 (${res.intent})`, 'ok');
    } catch (e: any) {
      onToast(`指令执行失败: ${e.message}`, 'err');
    } finally {
      setSending(false);
    }
  };

  const handleSpotCheck = async (
    rawId: number,
    verdict: 'keep_signal' | 'good_drop' | 'move_faq'
  ) => {
    setBusySpotId(rawId);
    try {
      const res = await api.submitSpotCheck(rawId, verdict);
      const gateMsg = res.promotion_gate?.promoted
        ? ' · 已通过晋升门槛自动更新规则宪法！'
        : res.promotion_gate
        ? ` · 已记录候选规则（${res.promotion_gate.rule?.correction_count || 1}/${res.promotion_gate.rule?.promotion_threshold || 2}），不因单次纠偏污染全局`
        : ' · 已写入 Episodic 灰区判例库';
      onToast(`盲盒判定完成${gateMsg}`, 'ok');
      await onRefresh();
    } catch (e: any) {
      onToast(`抽检失败: ${e.message}`, 'err');
    } finally {
      setBusySpotId(null);
    }
  };

  const handleBeeperPhysicalTriage = async (
    chatId: string,
    mode: 'low_priority' | 'archive'
  ) => {
    if (!chatId || chatId.startsWith('sandbox_')) {
      onToast('沙盒演示会话无法调用真实 Beeper；连接本机 Beeper 后可一键物理分流。', 'warn');
      return;
    }
    try {
      const res = await api.beeperTriageChat(chatId, {
        is_low_priority: mode === 'low_priority' ? true : undefined,
        is_archived: mode === 'archive' ? true : undefined,
      });
      onToast(res.message || '已完成 Beeper 收件箱物理分流', res.ok ? 'ok' : 'warn');
    } catch (e: any) {
      onToast(`分流失败: ${e.message}`, 'err');
    }
  };

  const isEmpty = !briefing || briefing.scanned_total === 0;

  return (
    <div className="grid grid-cols-1 xl:grid-cols-[1.2fr_0.95fr] gap-5 items-start">
      {/* Left column: Daily Briefing Card + Borderline Spot Check */}
      <div className="space-y-5">
        {/* Daily Briefing Header Card */}
        <section className="rounded-xl border border-[#222630] bg-[#111318] overflow-hidden">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[#1E222B] px-5 py-4">
            <div>
              <div className="flex items-center gap-2">
                <span className="h-2 w-2 rounded-full bg-emerald-400" />
                <h2 className="text-[15px] font-semibold text-[#F1F3F8]">每日去重简报卡</h2>
                <span className="font-mono text-[11px] text-[#697284]">
                  {briefing ? formatShortTime(briefing.generated_at) : '—'}
                </span>
              </div>
              <p className="mt-0.5 text-xs text-[#838C9E]">
                注意力防火墙已自动压噪、剥离使用咨询，并按 One-ID 独立用户跨渠道合并去重。
              </p>
            </div>
            {isEmpty && (
              <button
                onClick={onLoadSandbox}
                className="inline-flex items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#6E7AF0] transition"
              >
                <Sparkles className="h-3.5 w-3.5"/>
                导入 hypit 四渠道沙盒体验
              </button>
            )}
          </div>

          {/* Compact Metric Strip */}
          <div className="grid grid-cols-2 sm:grid-cols-4 divide-y sm:divide-y-0 sm:divide-x divide-[#1E222B] border-b border-[#1E222B]">
            <div className="px-5 py-3.5">
              <div className="text-[11px] text-[#7D8699]">全渠道扫描</div>
              <div className="mt-1 font-mono text-2xl font-semibold text-[#F0F2F7]">
                {briefing?.scanned_total ?? 0}
              </div>
              <div className="mt-0.5 text-[11px] text-[#656E80]">Discord · X · GH · Reddit</div>
            </div>
            <div className="px-5 py-3.5">
              <div className="text-[11px] text-[#7D8699]">拦截噪音</div>
              <div className="mt-1 flex items-baseline gap-2">
                <span className="font-mono text-2xl font-semibold text-[#A2AAB9]">
                  {briefing?.noise_blocked ?? 0}
                </span>
                <span className="font-mono text-[11px] text-emerald-400">
                  {briefing?.noise_ratio_pct ?? 0}% 压噪
                </span>
              </div>
              <button
                onClick={() => setShowNoise((v) => !v)}
                className="mt-0.5 text-[11px] text-[#7E8AEF] hover:underline"
              >
                {showNoise ? '收起噪音池' : '抽查拦截明细'}
              </button>
            </div>
            <div className="px-5 py-3.5">
              <div className="text-[11px] text-[#7D8699]">使用咨询分流</div>
              <div className="mt-1 font-mono text-2xl font-semibold text-sky-300">
                {briefing?.support_faq_count ?? 0}
              </div>
              <button
                onClick={() => setShowFaq((v) => !v)}
                className="mt-0.5 text-[11px] text-[#7E8AEF] hover:underline"
              >
                {showFaq ? '收起咨询池' : '查看 FAQ 统计'}
              </button>
            </div>
            <div className="px-5 py-3.5">
              <div className="text-[11px] text-[#7D8699]">去重待拍板议题</div>
              <div className="mt-1 flex items-baseline gap-2">
                <span className="font-mono text-2xl font-semibold text-[#B4BDFF]">
                  {briefing?.active_topics_count ?? 0}
                </span>
                {(briefing?.resurfaced_count ?? 0) > 0 && (
                  <span className="inline-flex items-center gap-0.5 font-mono text-[11px] text-amber-300">
                    <Flame className="h-3 w-3"/>
                    {briefing?.resurfaced_count} 重浮
                  </span>
                )}
              </div>
              <div className="mt-0.5 text-[11px] text-[#656E80]">
                休眠池 {briefing?.snoozed_count ?? 0} 项
              </div>
            </div>
          </div>

          {/* Optional Noise / FAQ expandable preview + Beeper physical triage */}
          {showNoise && (
            <div className="border-b border-[#1E222B] bg-[#0D0F14] px-5 py-3.5 space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium text-[#A4ADBF]">
                  已拦截噪音样本（支持直接将 Beeper 水聊频道物理归档 / 降优）
                </span>
                <span className="font-mono text-[11px] text-[#666F82]">
                  {briefing?.noise_items?.length || 0} 条预览
                </span>
              </div>
              {briefing?.noise_items?.length ? (
                <div className="space-y-1.5">
                  {briefing.noise_items.map((n) => (
                    <div
                      key={n.id}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[#1E232E] bg-[#12151C] px-3 py-2 text-xs"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <ChannelBadge source={n.source_type}/>
                          <span className="text-[#CBD2E0] font-medium">{n.author_display}</span>
                          <span className="text-[#6B7487]">{n.channel_name}</span>
                        </div>
                        <div className="mt-1 truncate text-[#97A0B2]">
                          {n.original_content || n.title}
                        </div>
                        <div className="mt-0.5 text-[11px] text-[#6C7689]">
                          拦截依据：{n.triage_reason}
                        </div>
                      </div>
                      {(n.source_type === 'discord' || n.source_type === 'x') && (
                        <div className="flex items-center gap-1.5">
                          <button
                            onClick={() => handleBeeperPhysicalTriage(n.chat_id || '', 'low_priority')}
                            className="inline-flex items-center gap-1 rounded border border-[#2A303E] bg-[#181C26] px-2 py-1 text-[11px] text-[#AEB7C8] hover:text-white"
                          >
                            <VolumeX className="h-3 w-3"/>
                            标为低优
                          </button>
                          <button
                            onClick={() => handleBeeperPhysicalTriage(n.chat_id || '', 'archive')}
                            className="inline-flex items-center gap-1 rounded border border-[#2A303E] bg-[#181C26] px-2 py-1 text-[11px] text-[#AEB7C8] hover:text-white"
                          >
                            <Archive className="h-3 w-3"/>
                            归档
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <div className="text-xs text-[#697284]">暂无拦截噪音记录。</div>
              )}
            </div>
          )}

          {showFaq && (
            <div className="border-b border-[#1E222B] bg-[#0D0F14] px-5 py-3.5 space-y-2">
              <div className="text-xs font-medium text-sky-300">
                使用咨询池（已自动移出产品需求队列，仅保留热点统计）
              </div>
              {briefing?.faq_items?.length ? (
                <div className="space-y-1.5">
                  {briefing.faq_items.map((f) => (
                    <div
                      key={f.id}
                      className="flex items-center justify-between gap-2 rounded-md border border-[#1E232E] bg-[#12151C] px-3 py-2 text-xs"
                    >
                      <div className="min-w-0">
                        <div className="flex items-center gap-2">
                          <ChannelBadge source={f.source_type}/>
                          <span className="text-[#D4DAE6] truncate">{f.title}</span>
                        </div>
                        <div className="mt-0.5 text-[11px] text-[#707A8E]">
                          {f.author_display} · {f.channel_name} · {f.triage_reason}
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="text-xs text-[#697284]">暂无使用咨询记录。</div>
              )}
            </div>
          )}

          {/* Top Deduplicated Topics */}
          <div className="divide-y divide-[#1C2029]">
            <div className="flex items-center justify-between px-5 py-2.5 bg-[#13161D]">
              <span className="text-[11px] font-semibold uppercase tracking-wider text-[#858E9F]">
                今日去重议题（点击展开 7 项客观维度与原话抽屉）
              </span>
              <span className="text-[11px] text-[#666F82]">无黑盒打分 · 按重浮与活跃排序</span>
            </div>
            {briefing?.top_topics?.length ? (
              briefing.top_topics.map((topic) => (
                <button
                  key={topic.id}
                  onClick={() => onSelectTopic(topic)}
                  className="w-full text-left px-5 py-3.5 hover:bg-[#171B23] transition flex items-start justify-between gap-4 group"
                >
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-[11px] text-[#6C7587]">#{topic.id}</span>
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
                    <div className="text-[13.5px] font-medium text-[#EEF0F6] group-hover:text-white">
                      {topic.title}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-[#8891A3]">
                      <span className="text-[#CBD2E0]">
                        {topic.dimensions?.independent_reach?.value}
                      </span>
                      <span>·</span>
                      <span>{topic.dimensions?.evidence_completeness?.value}</span>
                    </div>
                  </div>
                  <ChevronRight className="h-4 w-4 shrink-0 text-[#586173] group-hover:text-[#A5B0FF] mt-1 transition"/>
                </button>
              ))
            ) : (
              <div className="px-5 py-8 text-center text-xs text-[#737C8F]">
                暂无去重议题。点击右上角「导入沙盒」或前往「生态发现」拉取真实 hypit 数据。
              </div>
            )}
          </div>
        </section>

        {/* Borderline Spot Check (3-Second Blind Box) */}
        <section className="rounded-xl border border-[#242936] bg-[#111318] overflow-hidden">
          <div className="flex items-center justify-between border-b border-[#1E222B] px-5 py-3.5">
            <div className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-amber-300"/>
              <h3 className="text-sm font-semibold text-[#EEF0F6]">灰区盲盒抽检（Borderline Spot Check）</h3>
            </div>
            <span className="text-[11px] text-[#7D8699]">3 秒点选 · 自动沉淀 Episodic 判例与晋升门槛</span>
          </div>
          <div className="divide-y divide-[#1D212A]">
            {briefing?.borderline_spot_checks?.length ? (
              briefing.borderline_spot_checks.map((item) => (
                <div key={item.id} className="px-5 py-3.5 space-y-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <ChannelBadge source={item.source_type}/>
                      <span className="text-xs font-medium text-[#E0E4EE]">{item.author_display}</span>
                      <span className="text-[11px] text-[#6B7487]">{item.channel_name}</span>
                    </div>
                    <span className="font-mono text-[11px] text-amber-300/90">
                      当前初筛：{item.triage_pool}
                    </span>
                  </div>
                  <div className="text-xs font-medium text-[#D6DBE6]">{item.title}</div>
                  <p className="text-xs text-[#9AA3B5] leading-relaxed">{item.original_content}</p>
                  <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                    <span className="text-[11px] text-[#6D7688]">初筛理由：{item.triage_reason}</span>
                    <div className="flex items-center gap-2">
                      <button
                        disabled={busySpotId === item.id}
                        onClick={() => handleSpotCheck(item.id, 'keep_signal')}
                        className="inline-flex items-center gap-1 rounded-md border border-emerald-500/35 bg-emerald-500/12 px-2.5 py-1 text-[11px] font-medium text-emerald-200 hover:bg-emerald-500/22 disabled:opacity-50"
                      >
                        <CheckCircle2 className="h-3 w-3"/>
                        该留（提为信号）
                      </button>
                      <button
                        disabled={busySpotId === item.id}
                        onClick={() => handleSpotCheck(item.id, 'good_drop')}
                        className="inline-flex items-center gap-1 rounded-md border border-[#303747] bg-[#181C24] px-2.5 py-1 text-[11px] font-medium text-[#C5CCDA] hover:bg-[#222836] disabled:opacity-50"
                      >
                        <Trash2 className="h-3 w-3"/>
                        扔得好
                      </button>
                      <button
                        disabled={busySpotId === item.id}
                        onClick={() => handleSpotCheck(item.id, 'move_faq')}
                        className="inline-flex items-center gap-1 rounded-md border border-sky-500/30 bg-sky-500/10 px-2.5 py-1 text-[11px] font-medium text-sky-200 hover:bg-sky-500/20 disabled:opacity-50"
                      >
                        <HelpCircle className="h-3 w-3"/>
                        归咨询池
                      </button>
                    </div>
                  </div>
                </div>
              ))
            ) : (
              <div className="px-5 py-6 text-center text-xs text-[#70798C]">
                当前没有待抽检的灰区边缘样本（已完成抽检的记录可在 Memory 面板 Episodic 判例库查看）。
              </div>
            )}
          </div>
        </section>
      </div>

      {/* Right column: Command Room Natural Language Console */}
      <section className="rounded-xl border border-[#222630] bg-[#111318] flex flex-col h-[calc(100vh-148px)] min-h-[560px] sticky top-5">
        <div className="border-b border-[#1E222B] px-5 py-4">
          <div className="flex items-center gap-2">
            <Terminal className="h-4 w-4 text-[#8A95F8]"/>
            <h2 className="text-[15px] font-semibold text-[#F1F3F8]">司令部自然语言控制台</h2>
          </div>
          <p className="mt-0.5 text-xs text-[#838C9E]">
            直接打字立规矩、纠偏合并拆分、做改动前影响面预演（Pre-Flight Check）或闭环回响（Close the Loop）。
          </p>
        </div>

        {/* Quick prompts */}
        <div className="border-b border-[#1C2029] px-4 py-2.5 flex flex-wrap gap-1.5 bg-[#0E1015]">
          {QUICK_COMMANDS.map((cmd) => (
            <button
              key={cmd.label}
              disabled={sending}
              onClick={() => handleSend(cmd.text)}
              className="inline-flex items-center gap-1 rounded-md border border-[#262C3B] bg-[#151922] px-2.5 py-1 text-[11px] text-[#B8C0D0] hover:border-[#5E6AD2]/60 hover:text-white transition"
            >
              <ArrowUpRight className="h-3 w-3 text-[#838EF5]"/>
              {cmd.label}
            </button>
          ))}
        </div>

        {/* Conversation feed */}
        <div className="flex-1 overflow-y-auto px-4 py-4 space-y-3">
          {history.length === 0 && (
            <div className="rounded-lg border border-dashed border-[#262C3A] bg-[#0D0F14] p-4 text-xs text-[#838C9E] space-y-2">
              <div className="font-medium text-[#CBD2E0]">试试直接对 Bot 下指令：</div>
              <ul className="space-y-1 list-disc list-inside text-[#939CAF]">
                <li>“以后凡是提拖拽时间轴的直接拦截” → 写入版本化规则宪法</li>
                <li>“把 @mayachen_ai 设为重点关注” → 标记核心人物档案</li>
                <li>“议题 1 和议题 2 合并” 或 “把议题 1 拆开” → 即时重算去重维度</li>
                <li>“如果我改掉 SVML 语法，过去谁吐槽或依赖过？” → 全渠道影响面预演</li>
                <li>“PR #514 修好了，当初谁提过？” → 闭环回响并给出通知名单</li>
              </ul>
            </div>
          )}

          {history.map((item) => {
            const isUser = item.role === 'user';
            const hits = item.action_payload?.hits;
            const rule = item.action_payload?.rule;
            return (
              <div
                key={item.id}
                className={`flex flex-col ${isUser ? 'items-end' : 'items-start'}`}
              >
                <div
                  className={`max-w-[92%] rounded-lg px-3.5 py-2.5 text-xs leading-relaxed ${
                    isUser
                      ? 'bg-[#5E6AD2]/22 border border-[#5E6AD2]/40 text-[#ECEFFF]'
                      : 'bg-[#161922] border border-[#242A37] text-[#D8DDE8]'
                  }`}
                >
                  {!isUser && item.intent && (
                    <div className="mb-1 flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-[#8C96F6]">
                      <Layers className="h-3 w-3"/>
                      {item.intent}
                    </div>
                  )}
                  <div className="whitespace-pre-wrap">{item.message}</div>

                  {rule && (
                    <div className="mt-2 rounded border border-emerald-500/25 bg-emerald-500/8 px-2.5 py-1.5 font-mono text-[11px] text-emerald-200">
                      Rule v{rule.version} · {rule.status} · {rule.title}
                      {rule.diff_summary && (
                        <div className="mt-0.5 text-emerald-300/80 whitespace-pre-wrap">
                          {rule.diff_summary}
                        </div>
                      )}
                    </div>
                  )}

                  {Array.isArray(hits) && hits.length > 0 && (
                    <div className="mt-2 space-y-1.5">
                      {hits.slice(0, 6).map((h: any, idx: number) => (
                        <div
                          key={idx}
                          className="rounded border border-[#282F3E] bg-[#0F1218] px-2.5 py-1.5 text-[11px]"
                        >
                          <div className="flex items-center gap-2">
                            <ChannelBadge source={h.source_type}/>
                            <span className="font-medium text-[#E4E8F0]">
                              {h.author_display || h.author_handle}
                            </span>
                            <span className="text-[#6E7789]">{h.channel_name}</span>
                          </div>
                          <div className="mt-1 text-[#A4ADBF] line-clamp-2">
                            {h.title || h.content}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
                <span className="mt-1 px-1 font-mono text-[10px] text-[#5D6678]">
                  {formatShortTime(item.created_at)}
                </span>
              </div>
            );
          })}
          <div ref={endRef} />
        </div>

        {/* Input box */}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            handleSend();
          }}
          className="border-t border-[#1E222B] p-3 flex items-center gap-2 bg-[#0E1015]"
        >
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="输入指令：立规矩 / 合并议题 / Pre-Flight 预演 / Close the Loop..."
            className="flex-1 rounded-md border border-[#282E3C] bg-[#141720] px-3 py-2 text-xs text-[#EEF1F7] placeholder-[#616A7C] focus:border-[#5E6AD2] focus:outline-none"
          />
          <button
            type="submit"
            disabled={sending || !input.trim()}
            className="inline-flex items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3.5 py-2 text-xs font-medium text-white hover:bg-[#6E7AF0] disabled:opacity-45 transition"
          >
            <Send className="h-3.5 w-3.5"/>
            执行
          </button>
        </form>
      </section>
    </div>
  );
}

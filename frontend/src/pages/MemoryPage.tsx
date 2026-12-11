import React, { useEffect, useState } from 'react';
import {
  Brain,
  RotateCcw,
  ArrowUpCircle,
  Plus,
  Users,
  BookOpen,
  History,
  Star,
  Merge,
  ShieldCheck,
} from 'lucide-react';
import { api } from '../api';
import type { MemorySnapshot } from '../types';
import { ChannelBadge, formatShortTime } from '../components/Badges';

interface MemoryPageProps {
  onRefreshGlobal: () => Promise<void>;
  onToast: (msg: string, tone?: 'ok' | 'warn' | 'err') => void;
}

export function MemoryPage({ onRefreshGlobal, onToast }: MemoryPageProps) {
  const [memory, setMemory] = useState<MemorySnapshot | null>(null);
  const [tab, setTab] = useState<'procedural' | 'semantic' | 'episodic'>('procedural');
  const [loading, setLoading] = useState(false);

  const [ruleTitle, setRuleTitle] = useState('');
  const [ruleType, setRuleType] = useState('triage_noise');
  const [ruleText, setRuleText] = useState('');
  const [ruleKeywords, setRuleKeywords] = useState('');

  const [primaryUserId, setPrimaryUserId] = useState('');
  const [secondaryUserId, setSecondaryUserId] = useState('');

  const [factKey, setFactKey] = useState('version_focus');
  const [factCategory, setFactCategory] = useState('version_focus');
  const [factContent, setFactContent] = useState('');

  const load = async () => {
    setLoading(true);
    try {
      const m = await api.getMemory();
      setMemory(m);
    } catch (e: any) {
      onToast(`加载三层记忆失败: ${e.message}`, 'err');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const handlePromote = async (ruleId: number) => {
    try {
      await api.promoteRule(ruleId);
      onToast(`规则 #${ruleId} 已通过晋升门槛并生效`, 'ok');
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`晋升失败: ${e.message}`, 'err');
    }
  };

  const handleRollback = async (ruleId: number) => {
    try {
      await api.rollbackRule(ruleId);
      onToast(`已撤销/回滚规则 #${ruleId} 并恢复前一版本`, 'ok');
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`回滚失败: ${e.message}`, 'err');
    }
  };

  const handleAddRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ruleTitle.trim() || !ruleText.trim()) return;
    try {
      const kws = ruleKeywords
        .split(/[,，\s]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      const slug = `manual_${Date.now().toString(36)}`;
      await api.createRule({
        rule_key: slug,
        rule_type: ruleType,
        title: ruleTitle.trim(),
        rule_text: ruleText.trim(),
        pattern_keywords: kws,
        explicit_command: true,
      });
      setRuleTitle('');
      setRuleText('');
      setRuleKeywords('');
      onToast('已写入新规则（明示立规矩直接生效并记录版本 Diff）', 'ok');
      await load();
    } catch (e: any) {
      onToast(`创建规则失败: ${e.message}`, 'err');
    }
  };

  const handleMergeUsers = async () => {
    if (!primaryUserId || !secondaryUserId || primaryUserId === secondaryUserId) return;
    try {
      await api.mergeUsers(Number(primaryUserId), Number(secondaryUserId));
      setPrimaryUserId('');
      setSecondaryUserId('');
      onToast('已完成跨渠道 One-ID 人物合并，并重算全部议题独立影响人数', 'ok');
      await load();
      await onRefreshGlobal();
    } catch (e: any) {
      onToast(`合并失败: ${e.message}`, 'err');
    }
  };

  const handleAddFact = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!factKey.trim() || !factContent.trim()) return;
    try {
      await api.createFact({
        fact_key: factKey.trim(),
        category: factCategory,
        content: factContent.trim(),
      });
      setFactContent('');
      onToast('已记录事实更新，旧冲突条目已自动时序失效（Temporal Invalidation）', 'ok');
      await load();
    } catch (e: any) {
      onToast(`更新事实失败: ${e.message}`, 'err');
    }
  };

  const activeUsers = (memory?.semantic_users || []).filter((u) => !u.invalidated_at);

  return (
    <div className="min-w-0 space-y-4 wrap-anywhere">
      <section className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[#222630] bg-[#111318] p-3 sm:p-4">
        <div className="min-w-0">
          <h2 className="font-display text-sm font-semibold text-[#F0F2F7] flex items-center gap-2">
            <Brain className="h-4 w-4 shrink-0 text-[#8A95F8]" />
            三层记忆透明面板（Continual Learning Memory）
          </h2>
          <p className="mt-0.5 text-xs text-[#8A93A5]">
            完全白盒可审计：Procedural（晋升门槛 + Diff + 回滚）、Semantic（One-ID + 客观计数 + 时序覆盖）、Episodic（灰区真实判例）。
          </p>
        </div>

        <div className="grid w-full grid-cols-3 gap-1 rounded-lg border border-[#242935] bg-[#0D0F14] p-1 sm:flex sm:w-auto sm:items-center">
          <button
            type="button"
            aria-pressed={tab === 'procedural'}
            onClick={() => setTab('procedural')}
            className={`min-h-11 rounded-md px-1 py-1.5 text-xs font-medium transition sm:min-h-0 sm:px-3 ${
              tab === 'procedural'
                ? 'bg-[#5E6AD2]/20 text-[#CBD1FF] border border-[#5E6AD2]/40'
                : 'text-[#8B94A6] hover:text-[#E5E8F0]'
            }`}
          >
            规则宪法层 ({memory?.procedural.length ?? 0})
          </button>
          <button
            type="button"
            aria-pressed={tab === 'semantic'}
            onClick={() => setTab('semantic')}
            className={`min-h-11 rounded-md px-1 py-1.5 text-xs font-medium transition sm:min-h-0 sm:px-3 ${
              tab === 'semantic'
                ? 'bg-[#5E6AD2]/20 text-[#CBD1FF] border border-[#5E6AD2]/40'
                : 'text-[#8B94A6] hover:text-[#E5E8F0]'
            }`}
          >
            人物与事实 ({activeUsers.length})
          </button>
          <button
            type="button"
            aria-pressed={tab === 'episodic'}
            onClick={() => setTab('episodic')}
            className={`min-h-11 rounded-md px-1 py-1.5 text-xs font-medium transition sm:min-h-0 sm:px-3 ${
              tab === 'episodic'
                ? 'bg-[#5E6AD2]/20 text-[#CBD1FF] border border-[#5E6AD2]/40'
                : 'text-[#8B94A6] hover:text-[#E5E8F0]'
            }`}
          >
            灰区判例库 ({memory?.episodic.length ?? 0})
          </button>
        </div>
      </section>

      {tab === 'procedural' && (
        <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
          <section className="min-w-0 divide-y divide-[#1A1E27] rounded-xl border border-[#222630] bg-[#111318] xl:col-span-2">
            <div className="flex flex-col gap-1.5 px-3 py-3 sm:flex-row sm:items-center sm:justify-between sm:gap-3 sm:px-4">
              <div className="flex min-w-0 items-center gap-2">
                <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-400" />
                <span className="text-xs font-semibold text-[#E8ECF4]">
                  规则版本栈 & Diff 审计（支持一键回滚）
                </span>
              </div>
              <span className="text-[11px] text-[#757E91]">
                单次抽检纠偏仅入 Candidate，达阈值或口头立规矩才晋升 Active
              </span>
            </div>

            {(memory?.procedural || []).map((rule) => {
              const statusStyle =
                rule.status === 'active'
                  ? 'bg-emerald-500/12 text-emerald-300 border-emerald-500/30'
                  : rule.status === 'candidate'
                  ? 'bg-amber-500/12 text-amber-300 border-amber-500/35'
                  : rule.status === 'rolled_back'
                  ? 'bg-rose-500/12 text-rose-300 border-rose-500/30'
                  : 'bg-zinc-800 text-zinc-400 border-zinc-700';

              return (
                <div key={rule.id} className="space-y-2 p-3 transition hover:bg-[#151821] sm:p-4">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-[11px] text-[#8E98AC]">
                          v{rule.version}
                        </span>
                        <span className="text-xs font-semibold text-[#F0F2F7]">
                          {rule.title}
                        </span>
                        <span
                          className={`rounded-full border px-2 py-0.5 text-[10px] font-medium ${statusStyle}`}
                        >
                          {rule.status}
                        </span>
                        <span className="rounded bg-[#1A1E29] px-1.5 py-0.5 font-mono text-[10px] text-[#9099AD]">
                          {rule.rule_type}
                        </span>
                        {rule.status === 'candidate' && (
                          <span className="font-mono text-[10px] text-amber-300">
                            晋升进度 {rule.correction_count}/{rule.promotion_threshold}
                          </span>
                        )}
                      </div>
                      <p className="text-xs text-[#BCC4D6] leading-relaxed">{rule.rule_text}</p>
                    </div>

                    <div className="flex items-center gap-1.5 shrink-0">
                      {rule.status === 'candidate' && (
                        <button
                          type="button"
                          onClick={() => handlePromote(rule.id)}
                          className="inline-flex min-h-11 items-center gap-1 rounded border border-emerald-500/35 bg-emerald-500/12 px-2 py-1 text-[11px] text-emerald-300 hover:bg-emerald-500/20 sm:min-h-0"
                        >
                          <ArrowUpCircle className="h-3 w-3" />
                          提前晋升
                        </button>
                      )}
                      {rule.status === 'active' && (
                        <button
                          type="button"
                          onClick={() => handleRollback(rule.id)}
                          className="inline-flex min-h-11 items-center gap-1 rounded border border-rose-500/30 bg-rose-500/10 px-2 py-1 text-[11px] text-rose-300 hover:bg-rose-500/20 sm:min-h-0"
                        >
                          <RotateCcw className="h-3 w-3" />
                          一键回滚
                        </button>
                      )}
                    </div>
                  </div>

                  {rule.pattern_keywords && rule.pattern_keywords.length > 0 && (
                    <div className="flex flex-wrap gap-1">
                      {rule.pattern_keywords.map((kw, i) => (
                        <span
                          key={i}
                          className="rounded border border-[#262C3A] bg-[#0F1218] px-1.5 py-0.5 font-mono text-[10px] text-[#98A3BC]"
                        >
                          {kw}
                        </span>
                      ))}
                    </div>
                  )}

                  {rule.diff_summary && (
                    <div className="rounded-md border border-[#222734] bg-[#0D1016] px-2.5 py-1.5 font-mono text-[11px] text-[#8E98B0]">
                      Diff: {rule.diff_summary}
                    </div>
                  )}
                  <div className="text-[10px] font-mono text-[#626B7E]">
                    key={rule.rule_key} · by={rule.created_by} · {formatShortTime(rule.created_at)}
                  </div>
                </div>
              );
            })}
          </section>

          <section className="h-fit min-w-0 space-y-3 rounded-xl border border-[#222630] bg-[#111318] p-3 sm:p-4">
            <h3 className="text-xs font-semibold text-[#E8ECF4] flex items-center gap-1.5">
              <Plus className="h-3.5 text-[#8A95F8] w-3.5" />
              新增显式过滤 / 拟稿规则
            </h3>
            <form onSubmit={handleAddRule} className="space-y-3">
              <div>
                <label htmlFor="rule-type" className="mb-1 block text-[11px] text-[#8A93A5]">规则类型</label>
                <select
                  id="rule-type"
                  value={ruleType}
                  onChange={(e) => setRuleType(e.target.value)}
                  className="min-h-11 w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-2.5 py-1.5 text-base text-[#E8ECF4] sm:min-h-0 sm:text-xs"
                >
                  <option value="triage_noise">拦截噪音 / NON_GOALS</option>
                  <option value="triage_faq">归入纯使用咨询池</option>
                  <option value="consolidation">跨渠道合并规则</option>
                  <option value="draft_style">拟稿口吻规范</option>
                </select>
              </div>
              <div>
                <label htmlFor="rule-title" className="mb-1 block text-[11px] text-[#8A93A5]">规则标题</label>
                <input
                  id="rule-title"
                  value={ruleTitle}
                  onChange={(e) => setRuleTitle(e.target.value)}
                  placeholder="例如：拦截非核心 SaaS 托管追问"
                  className="min-h-11 w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-2.5 py-1.5 text-base text-[#E8ECF4] placeholder-[#5F687B] sm:min-h-0 sm:text-xs"
                />
              </div>
              <div>
                <label htmlFor="rule-text" className="mb-1 block text-[11px] text-[#8A93A5]">规则说明</label>
                <textarea
                  id="rule-text"
                  value={ruleText}
                  onChange={(e) => setRuleText(e.target.value)}
                  rows={3}
                  placeholder="明确何时拦截、保留或如何拟稿..."
                  className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-2.5 py-1.5 text-base text-[#E8ECF4] placeholder-[#5F687B] sm:text-xs"
                />
              </div>
              <div>
                <label htmlFor="rule-keywords" className="mb-1 block text-[11px] text-[#8A93A5]">
                  触发关键词（逗号分隔）
                </label>
                <input
                  id="rule-keywords"
                  value={ruleKeywords}
                  onChange={(e) => setRuleKeywords(e.target.value)}
                  placeholder="drag-and-drop, timeline, premiere"
                  className="min-h-11 w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-2.5 py-1.5 text-base text-[#E8ECF4] placeholder-[#5F687B] sm:min-h-0 sm:text-xs"
                />
              </div>
              <button
                type="submit"
                className="min-h-11 w-full rounded-md bg-[#5E6AD2] py-2 text-xs font-medium text-white transition hover:bg-[#6E7AF0] sm:min-h-0"
              >
                写入规则宪法并生效
              </button>
            </form>
          </section>
        </div>
      )}

      {tab === 'semantic' && (
        <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
          <section className="min-w-0 divide-y divide-[#1A1E27] rounded-xl border border-[#222630] bg-[#111318] xl:col-span-2">
            <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-3 sm:px-4">
              <div className="flex min-w-0 items-center gap-2">
                <Users className="h-4 w-4 shrink-0 text-sky-400" />
                <span className="text-xs font-semibold text-[#E8ECF4]">
                  跨渠道 One-ID 人物客观档案（无黑盒评分，仅事实计数）
                </span>
              </div>
              <div className="grid w-full min-w-0 gap-1.5 sm:flex sm:w-auto sm:flex-wrap sm:items-center">
                <select
                  aria-label="保留主档案"
                  value={primaryUserId}
                  onChange={(e) => setPrimaryUserId(e.target.value)}
                  className="min-h-11 w-full min-w-0 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-base text-[#DCE1EC] sm:min-h-0 sm:w-auto sm:max-w-48 sm:text-[11px]"
                >
                  <option value="">保留主档案...</option>
                  {activeUsers.map((u) => (
                    <option key={u.id} value={u.id}>
                      #{u.id} {u.display_name}
                    </option>
                  ))}
                </select>
                <select
                  aria-label="并入重复账号"
                  value={secondaryUserId}
                  onChange={(e) => setSecondaryUserId(e.target.value)}
                  className="min-h-11 w-full min-w-0 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-base text-[#DCE1EC] sm:min-h-0 sm:w-auto sm:max-w-48 sm:text-[11px]"
                >
                  <option value="">并入重复账号...</option>
                  {activeUsers
                    .filter((u) => String(u.id) !== primaryUserId)
                    .map((u) => (
                      <option key={u.id} value={u.id}>
                        #{u.id} {u.display_name}
                      </option>
                    ))}
                </select>
                <button
                  type="button"
                  onClick={handleMergeUsers}
                  disabled={!primaryUserId || !secondaryUserId}
                  className="inline-flex min-h-11 items-center justify-center gap-1 rounded border border-[#31384A] bg-[#1A1E2B] px-2 py-1 text-[11px] text-[#E1E5F0] hover:bg-[#232A3C] disabled:opacity-40 sm:min-h-0"
                >
                  <Merge className="h-3 w-3" />
                  合并 One-ID
                </button>
              </div>
            </div>

            {activeUsers.map((u) => (
              <div
                key={u.id}
                className="flex flex-wrap items-center justify-between gap-3 px-3 py-3 hover:bg-[#151821] sm:px-4"
              >
                <div className="min-w-0 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-[11px] text-[#727B8E]">#{u.id}</span>
                    <span className="text-xs font-semibold text-[#EFF2F7]">{u.display_name}</span>
                    {Boolean(u.is_priority_watch) && (
                      <span className="inline-flex items-center gap-0.5 rounded bg-amber-500/15 border border-amber-500/35 px-1.5 py-0.5 text-[10px] font-medium text-amber-300">
                        <Star className="h-2.5 w-2.5" />
                        重点关注
                      </span>
                    )}
                    {u.role_badges.map((b, i) => (
                      <span
                        key={i}
                        className="rounded bg-[#1B1F2A] px-1.5 py-0.5 text-[10px] text-[#A2ACC0]"
                      >
                        {b}
                      </span>
                    ))}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {u.aliases.map((a, i) => (
                      <span
                        key={i}
                        className="inline-flex max-w-full items-center gap-1 rounded border border-[#252A37] bg-[#0E1117] px-1.5 py-0.5 text-[11px] text-[#B8C1D4]"
                      >
                        <ChannelBadge source={a.channel}/>
                        <span className="min-w-0 font-mono">{a.handle}</span>
                      </span>
                    ))}
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 font-mono text-[11px]">
                  <span className="text-emerald-300">历史采纳 {u.adopted_count}</span>
                  <span className="text-[#788296]">拦截噪音 {u.noise_count}</span>
                </div>
              </div>
            ))}
          </section>

          <section className="h-fit min-w-0 space-y-3 rounded-xl border border-[#222630] bg-[#111318] p-3 sm:p-4">
            <h3 className="text-xs font-semibold text-[#E8ECF4] flex items-center gap-1.5">
              <BookOpen className="h-3.5 text-amber-400 w-3.5" />
              版本焦点与时序事实（Temporal Invalidation）
            </h3>
            <form onSubmit={handleAddFact} className="space-y-2">
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                <input
                  aria-label="事实标识"
                  value={factKey}
                  onChange={(e) => setFactKey(e.target.value)}
                  placeholder="fact_key"
                  className="min-h-11 w-full min-w-0 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-base text-[#E6EAF2] sm:min-h-0 sm:text-xs"
                />
                <select
                  aria-label="事实分类"
                  value={factCategory}
                  onChange={(e) => setFactCategory(e.target.value)}
                  className="min-h-11 w-full min-w-0 rounded border border-[#282E3C] bg-[#0D0F14] px-2 py-1 text-base text-[#E6EAF2] sm:min-h-0 sm:text-xs"
                >
                  <option value="version_focus">version_focus</option>
                  <option value="non_goal">non_goal</option>
                  <option value="architecture">architecture</option>
                </select>
              </div>
              <textarea
                aria-label="新事实"
                value={factContent}
                onChange={(e) => setFactContent(e.target.value)}
                rows={2}
                placeholder="输入新事实（同 fact_key 会自动把旧记录标为 invalidated）"
                className="w-full rounded border border-[#282E3C] bg-[#0D0F14] px-2.5 py-1.5 text-base text-[#E6EAF2] placeholder-[#60697C] sm:text-xs"
              />
              <button
                type="submit"
                className="min-h-11 w-full rounded-md border border-[#323A4E] bg-[#1A1E2A] py-1.5 text-xs font-medium text-[#E4E9F4] hover:bg-[#23293A] sm:min-h-0"
              >
                覆盖更新事实
              </button>
            </form>

            <div className="space-y-2 pt-2 border-t border-[#1E222B]">
              {(memory?.semantic_facts || []).map((f) => (
                <div
                  key={f.id}
                  className={`rounded-lg border p-2.5 text-xs ${
                    f.invalidated_at
                      ? 'border-[#1E222B] bg-[#0D0F14] opacity-55 line-through'
                      : 'border-[#272D3C] bg-[#151822]'
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 font-mono text-[10px] text-[#828B9E]">
                    <span>
                      {f.fact_key} · {f.category}
                    </span>
                    <span>{f.invalidated_at ? '已时序失效' : '生效中'}</span>
                  </div>
                  <p className="mt-1 text-[#D8DFEE]">{f.content}</p>
                </div>
              ))}
            </div>
          </section>
        </div>
      )}

      {tab === 'episodic' && (
        <section className="min-w-0 divide-y divide-[#1A1E27] rounded-xl border border-[#222630] bg-[#111318]">
          <div className="flex flex-col gap-1.5 px-3 py-3 sm:flex-row sm:items-center sm:justify-between sm:gap-3 sm:px-4">
            <div className="flex min-w-0 items-center gap-2">
              <History className="h-4 w-4 shrink-0 text-amber-300" />
              <span className="text-xs font-semibold text-[#E8ECF4]">
                灰区盲盒抽检 & 主理人真实纠偏判例库
              </span>
            </div>
            <span className="text-[11px] text-[#757E91]">
              新消息进入灰区边界时，自动检索相似历史判例辅助分流
            </span>
          </div>

          {!loading && (memory?.episodic || []).length === 0 ? (
            <div className="p-8 text-center text-xs text-[#737C8F]">
              暂无判例。去「司令部简报」对底部 2~3 条灰区盲盒样本点一次「该留 / 扔得好」，判例会自动沉淀于此。
            </div>
          ) : (
            (memory?.episodic || []).map((ep) => (
              <div key={ep.id} className="space-y-1.5 p-3 hover:bg-[#151821] sm:p-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 flex-wrap items-center gap-2">
                    <ChannelBadge source={ep.channel}/>
                    <span className="font-mono text-[11px] text-[#8E97AB]">
                      原初筛: {ep.original_pool} → 主理人判定:{' '}
                      <strong className="text-[#E6EBF5]">{ep.founder_verdict}</strong>
                    </span>
                  </div>
                  <span className="font-mono text-[10px] text-[#666F82]">
                    {formatShortTime(ep.created_at)}
                  </span>
                </div>
                <p className="text-xs text-[#D5DCEA]">{ep.sample_text}</p>
                {ep.rationale && (
                  <p className="text-[11px] text-[#8D97AB]">理由：{ep.rationale}</p>
                )}
              </div>
            ))
          )}
        </section>
      )}
    </div>
  );
}

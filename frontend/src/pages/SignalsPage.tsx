import React, { useMemo, useState } from 'react';
import {
  Filter,
  GitPullRequest,
  Radio,
  Users,
  Clock,
  ChevronRight,
  AlertTriangle,
  Layers,
  Sparkles,
} from 'lucide-react';
import type { Topic } from '../types';
import { ChannelBadge, ModuleTag, StatusPill, formatShortTime } from '../components/Badges';

interface SignalsPageProps {
  topics: Topic[];
  loading: boolean;
  statusFilter: string;
  onStatusFilterChange: (status: string) => void;
  sortBy: string;
  onSortByChange: (sort: string) => void;
  onSelectTopic: (topic: Topic) => void;
  onLoadSandbox: () => Promise<void>;
}

const STATUS_TABS = [
  { id: 'active', label: '待拍板 / 重浮' },
  { id: 'resurfaced', label: '仅唤醒重浮' },
  { id: 'snoozed', label: '休眠观察池' },
  { id: 'adopted', label: '已采纳' },
  { id: 'declined', label: '已婉拒' },
  { id: 'all', label: '全部状态' },
];

const MODULES = [
  { id: 'all', label: '全部模块' },
  { id: 'svml-parser', label: 'svml-parser' },
  { id: 'runtime-worker', label: 'runtime-worker' },
  { id: 'caption-audio', label: 'caption-audio' },
  { id: 'byok-providers', label: 'byok-providers' },
  { id: 'studio-preview', label: 'studio-preview' },
  { id: 'cli-publish', label: 'cli-publish' },
  { id: 'docs-skills', label: 'docs-skills' },
  { id: 'core', label: 'core' },
];

export function SignalsPage({
  topics,
  loading,
  statusFilter,
  onStatusFilterChange,
  sortBy,
  onSortByChange,
  onSelectTopic,
  onLoadSandbox,
}: SignalsPageProps) {
  const [moduleFilter, setModuleFilter] = useState('all');
  const [withPrOnly, setWithPrOnly] = useState(false);
  const [multiChannelOnly, setMultiChannelOnly] = useState(false);
  const [searchText, setSearchText] = useState('');

  const filtered = useMemo(() => {
    const q = searchText.trim().toLowerCase();
    return topics.filter((t) => {
      if (moduleFilter !== 'all' && t.module !== moduleFilter) return false;
      if (withPrOnly && (!t.linked_pr_numbers || t.linked_pr_numbers.length === 0)) return false;
      if (multiChannelOnly && t.channel_count < 2) return false;
      if (q) {
        const hay = `${t.title} ${t.summary} ${t.module} ${(t.quotes || [])
          .map((x) => `${x.author_display} ${x.content}`)
          .join(' ')}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [topics, moduleFilter, withPrOnly, multiChannelOnly, searchText]);

  return (
    <div className="min-w-0 space-y-4 wrap-anywhere">
      {/* Multi-View Control Bar */}
      <div className="space-y-3 rounded-xl border border-[#222630] bg-[#111318] p-3 sm:p-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="grid w-full grid-cols-3 gap-1 sm:flex sm:w-auto sm:flex-wrap sm:items-center">
            {STATUS_TABS.map((tab) => (
              <button
                key={tab.id}
                type="button"
                aria-pressed={statusFilter === tab.id}
                onClick={() => onStatusFilterChange(tab.id)}
                className={`min-h-11 rounded-md px-1 py-1.5 text-xs font-medium transition sm:min-h-0 sm:px-2.5 ${
                  statusFilter === tab.id
                    ? 'bg-[#5E6AD2]/20 text-[#CBD1FF] border border-[#5E6AD2]/45'
                    : 'text-[#8B94A6] hover:text-[#E5E8F0] hover:bg-[#191D26] border border-transparent'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>

          <label className="flex w-full items-center gap-2 text-xs sm:w-auto">
            <span className="shrink-0 text-[#727B8E]">排序</span>
            <select
              value={sortBy}
              onChange={(e) => onSortByChange(e.target.value)}
              className="min-h-11 w-full min-w-0 rounded-md border border-[#292F3D] bg-[#0D0F14] px-2.5 py-1 text-base text-[#DCE0EA] focus:border-[#5E6AD2] focus:outline-none sm:min-h-0 sm:w-auto sm:text-xs"
            >
              <option value="recent">最近活跃（重浮置顶）</option>
              <option value="mentions">独立用户数最多</option>
              <option value="channels">跨渠道扩散最广</option>
            </select>
          </label>
        </div>

        <div className="grid grid-cols-2 items-center gap-2 border-t border-[#1C2029] pt-2 sm:flex sm:flex-wrap sm:pt-1">
          <div className="col-span-2 min-w-0 sm:min-w-50 sm:max-w-80 sm:flex-1">
            <input
              type="search"
              aria-label="检索议题"
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              placeholder="检索议题标题、原话关键词或作者..."
              className="min-h-11 w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-1.5 text-base text-[#E5E8F0] placeholder-[#5D6678] focus:border-[#5E6AD2] focus:outline-none sm:min-h-0 sm:text-xs"
            />
          </div>

          <div className="col-span-2 flex min-w-0 items-center gap-1.5">
            <Filter aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-[#6E7789]" />
            <select
              aria-label="筛选模块"
              value={moduleFilter}
              onChange={(e) => setModuleFilter(e.target.value)}
              className="min-h-11 w-full min-w-0 rounded-md border border-[#282E3C] bg-[#0D0F14] px-2 py-1.5 font-mono text-base text-[#CFD5E2] focus:border-[#5E6AD2] focus:outline-none sm:min-h-0 sm:w-auto sm:text-xs"
            >
              {MODULES.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>
          </div>

          <button
            type="button"
            aria-pressed={withPrOnly}
            onClick={() => setWithPrOnly((v) => !v)}
            className={`inline-flex min-h-11 items-center justify-center gap-1.5 rounded-md border px-2 py-1.5 text-xs transition sm:min-h-0 sm:px-2.5 ${
              withPrOnly
                ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-200'
                : 'border-[#282E3C] bg-[#0D0F14] text-[#959EB0] hover:text-white'
            }`}
          >
            <GitPullRequest className="h-3.5 w-3.5 shrink-0" />
            仅关联 PR
          </button>

          <button
            type="button"
            aria-pressed={multiChannelOnly}
            onClick={() => setMultiChannelOnly((v) => !v)}
            className={`inline-flex min-h-11 items-center justify-center gap-1.5 rounded-md border px-2 py-1.5 text-xs transition sm:min-h-0 sm:px-2.5 ${
              multiChannelOnly
                ? 'border-[#5E6AD2]/45 bg-[#5E6AD2]/18 text-[#C8CEFF]'
                : 'border-[#282E3C] bg-[#0D0F14] text-[#959EB0] hover:text-white'
            }`}
          >
            <Radio className="h-3.5 w-3.5 shrink-0" />
            多渠道共鸣 (≥2)
          </button>

          <span className="col-span-2 font-mono text-[11px] text-[#6E7789] sm:ml-auto">
            {filtered.length} 个去重议题 · 零黑盒打分
          </span>
        </div>
      </div>

      {/* Topic Cards List */}
      {loading ? (
        <div className="rounded-xl border border-[#222630] bg-[#111318] p-6 text-center text-xs text-[#7D8699] sm:p-10">
          正在加载客观信号队列...
        </div>
      ) : filtered.length === 0 ? (
        <div className="space-y-3 rounded-xl border border-dashed border-[#272D3B] bg-[#111318] p-6 text-center sm:p-10">
          <div className="text-sm font-medium text-[#D5DBE8]">当前视角下没有匹配的去重议题</div>
          <p className="text-xs text-[#7F889B]">
            可切换状态筛选、放宽模块条件，或先加载 hypit 四渠道高仿真沙盒数据体验完整信号流。
          </p>
          <button
            type="button"
            onClick={onLoadSandbox}
            className="inline-flex min-h-11 items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#6E7AF0] sm:min-h-0"
          >
            <Sparkles className="h-3.5 w-3.5" />
            一键导入 hypit 沙盒
          </button>
        </div>
      ) : (
        <div className="space-y-2.5">
          {filtered.map((topic) => {
            const dims = topic.dimensions;
            const channels = dims?.independent_reach?.channels || [];
            return (
              <article
                key={topic.id}
                className="group relative space-y-3 rounded-xl border border-[#222630] bg-[#111318] p-3 transition hover:border-[#363E52] hover:bg-[#151820] focus-within:border-[#8A95F8] sm:p-4"
              >
                <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
                  <div className="min-w-0 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-xs text-[#6B7487]">#{topic.id}</span>
                      <StatusPill status={topic.status}/>
                      <ModuleTag module={topic.module}/>
                      {channels.map((ch) => (
                        <ChannelBadge key={ch} source={ch}/>
                      ))}
                      {topic.linked_pr_numbers?.map((pr) => (
                        <span
                          key={pr}
                          className="font-mono text-[11px] px-1.5 py-0.5 rounded bg-emerald-500/12 text-emerald-300 border border-emerald-500/25"
                        >
                          PR #{pr}
                        </span>
                      ))}
                      {dims?.independent_reach?.single_user_crosspost && (
                        <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] bg-amber-500/12 text-amber-300 border border-amber-500/30">
                          <AlertTriangle className="h-3 w-3" />
                          同 1 人跨渠道发帖（按 1 人计）
                        </span>
                      )}
                    </div>
                    <h3 className="text-[15px] font-semibold text-[#F0F2F7] group-hover:text-white">
                      <button
                        type="button"
                        onClick={() => onSelectTopic(topic)}
                        className="block w-full cursor-pointer text-left after:absolute after:inset-0 after:rounded-xl after:content-[''] focus-visible:outline-none focus-visible:after:outline-2 focus-visible:after:outline-[#8A95F8]"
                      >
                        {topic.title}
                      </button>
                    </h3>
                    {topic.resurface_note && topic.status === 'resurfaced' && (
                      <div className="text-xs text-amber-300/95">{topic.resurface_note}</div>
                    )}
                  </div>

                  <div className="flex items-center justify-between gap-3 text-xs text-[#7D8699] sm:shrink-0">
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 sm:block sm:text-right">
                      <div className="inline-flex items-center gap-1 font-mono text-[#DCE1EC]">
                        <Users className="h-3.5 text-[#8A95F8] w-3.5" />
                        {topic.unique_users} 人 · {topic.channel_count} 源
                      </div>
                      <div className="flex items-center gap-1 font-mono text-[11px] text-[#666F82] sm:mt-0.5 sm:justify-end">
                        <Clock className="h-3 w-3" />
                        {formatShortTime(topic.last_activity_at)}
                      </div>
                    </div>
                    <ChevronRight className="group-hover:text-[#A5B0FF] h-4 text-[#555E70] transition w-4" />
                  </div>
                </div>

                {/* Compact 7 Objective Facts Strip */}
                <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-2 pt-2 border-t border-[#1B1F28] text-[11px]">
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">证据完整度</div>
                      <div className="mt-0.5 text-[#CFD5E3] sm:truncate">
                      {dims?.evidence_completeness?.value || '—'}
                    </div>
                  </div>
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">客观身份证明</div>
                    <div className="mt-0.5 text-[#CFD5E3] sm:truncate">
                      {dims?.objective_identity?.value || '—'}
                    </div>
                  </div>
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">资产碰撞 / PR 指纹</div>
                    <div className="mt-0.5 text-[#CFD5E3] sm:truncate">
                      {dims?.pr_diff_fingerprint?.has_pr
                        ? dims.pr_diff_fingerprint.value
                        : dims?.existing_asset_collision?.value || '—'}
                    </div>
                  </div>
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">可处理层级 · 节奏</div>
                    <div className="mt-0.5 text-[#CFD5E3] sm:truncate">
                      {dims?.actionability_layer?.value || '—'} · {dims?.temporal_rhythm?.value || '—'}
                    </div>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}

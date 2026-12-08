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
    <div className="space-y-4">
      {/* Multi-View Control Bar */}
      <div className="rounded-xl border border-[#222630] bg-[#111318] p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1">
            {STATUS_TABS.map((tab) => (
              <button
                key={tab.id}
                onClick={() => onStatusFilterChange(tab.id)}
                className={`rounded-md px-2.5 py-1.5 text-xs font-medium transition ${
                  statusFilter === tab.id
                    ? 'bg-[#5E6AD2]/20 text-[#CBD1FF] border border-[#5E6AD2]/45'
                    : 'text-[#8B94A6] hover:text-[#E5E8F0] hover:bg-[#191D26] border border-transparent'
                }`}
              >
                {tab.label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-2 text-xs">
            <span className="text-[#727B8E]">客观排序：</span>
            <select
              value={sortBy}
              onChange={(e) => onSortByChange(e.target.value)}
              className="rounded-md border border-[#292F3D] bg-[#0D0F14] px-2.5 py-1 text-xs text-[#DCE0EA] focus:border-[#5E6AD2] focus:outline-none"
            >
              <option value="recent">最近活跃（重浮置顶）</option>
              <option value="mentions">独立用户数最多</option>
              <option value="channels">跨渠道扩散最广</option>
            </select>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 pt-1 border-t border-[#1C2029]">
          <div className="relative flex-1 min-w-[200px] max-w-[320px]">
            <input
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              placeholder="检索议题标题、原话关键词或作者..."
              className="w-full rounded-md border border-[#282E3C] bg-[#0D0F14] px-3 py-1.5 text-xs text-[#E5E8F0] placeholder-[#5D6678] focus:border-[#5E6AD2] focus:outline-none"
            />
          </div>

          <div className="flex items-center gap-1.5">
            <Filter className="h-3.5 text-[#6E7789] w-3.5" />
            <select
              value={moduleFilter}
              onChange={(e) => setModuleFilter(e.target.value)}
              className="rounded-md border border-[#282E3C] bg-[#0D0F14] px-2 py-1.5 text-xs font-mono text-[#CFD5E2] focus:border-[#5E6AD2] focus:outline-none"
            >
              {MODULES.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>
          </div>

          <button
            onClick={() => setWithPrOnly((v) => !v)}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs border transition ${
              withPrOnly
                ? 'border-emerald-500/40 bg-emerald-500/15 text-emerald-200'
                : 'border-[#282E3C] bg-[#0D0F14] text-[#959EB0] hover:text-white'
            }`}
          >
            <GitPullRequest className="h-3.5 w-3.5" />
            仅关联 PR
          </button>

          <button
            onClick={() => setMultiChannelOnly((v) => !v)}
            className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1.5 text-xs border transition ${
              multiChannelOnly
                ? 'border-[#5E6AD2]/45 bg-[#5E6AD2]/18 text-[#C8CEFF]'
                : 'border-[#282E3C] bg-[#0D0F14] text-[#959EB0] hover:text-white'
            }`}
          >
            <Radio className="h-3.5 w-3.5" />
            多渠道共鸣 (≥2)
          </button>

          <span className="ml-auto font-mono text-[11px] text-[#6E7789]">
            {filtered.length} 个去重议题 · 零黑盒打分
          </span>
        </div>
      </div>

      {/* Topic Cards List */}
      {loading ? (
        <div className="rounded-xl border border-[#222630] bg-[#111318] p-10 text-center text-xs text-[#7D8699]">
          正在加载客观信号队列...
        </div>
      ) : filtered.length === 0 ? (
        <div className="rounded-xl border border-dashed border-[#272D3B] bg-[#111318] p-10 text-center space-y-3">
          <div className="text-sm font-medium text-[#D5DBE8]">当前视角下没有匹配的去重议题</div>
          <p className="text-xs text-[#7F889B]">
            可切换状态筛选、放宽模块条件，或先加载 hypit 四渠道高仿真沙盒数据体验完整信号流。
          </p>
          <button
            onClick={onLoadSandbox}
            className="inline-flex items-center gap-1.5 rounded-md bg-[#5E6AD2] px-3.5 py-1.5 text-xs font-medium text-white hover:bg-[#6E7AF0]"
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
              <div
                key={topic.id}
                onClick={() => onSelectTopic(topic)}
                className="cursor-pointer rounded-xl border border-[#222630] bg-[#111318] hover:border-[#363E52] hover:bg-[#151820] transition p-4 space-y-3 group"
              >
                <div className="flex items-start justify-between gap-4">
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
                      {topic.title}
                    </h3>
                    {topic.resurface_note && topic.status === 'resurfaced' && (
                      <div className="text-xs text-amber-300/95">{topic.resurface_note}</div>
                    )}
                  </div>

                  <div className="shrink-0 flex items-center gap-3 text-xs text-[#7D8699]">
                    <div className="text-right">
                      <div className="inline-flex items-center gap-1 font-mono text-[#DCE1EC]">
                        <Users className="h-3.5 text-[#8A95F8] w-3.5" />
                        {topic.unique_users} 人 · {topic.channel_count} 源
                      </div>
                      <div className="mt-0.5 font-mono text-[11px] text-[#666F82] flex items-center justify-end gap-1">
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
                    <div className="mt-0.5 text-[#CFD5E3] truncate">
                      {dims?.evidence_completeness?.value || '—'}
                    </div>
                  </div>
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">客观身份证明</div>
                    <div className="mt-0.5 text-[#CFD5E3] truncate">
                      {dims?.objective_identity?.value || '—'}
                    </div>
                  </div>
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">资产碰撞 / PR 指纹</div>
                    <div className="mt-0.5 text-[#CFD5E3] truncate">
                      {dims?.pr_diff_fingerprint?.has_pr
                        ? dims.pr_diff_fingerprint.value
                        : dims?.existing_asset_collision?.value || '—'}
                    </div>
                  </div>
                  <div className="rounded bg-[#0D0F14] px-2.5 py-1.5 border border-[#1C202B]">
                    <div className="text-[#6B7487]">可处理层级 · 节奏</div>
                    <div className="mt-0.5 text-[#CFD5E3] truncate">
                      {dims?.actionability_layer?.value || '—'} · {dims?.temporal_rhythm?.value || '—'}
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

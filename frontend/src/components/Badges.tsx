import React from 'react';
import {
  GitPullRequest,
  CircleDot,
  MessageSquare,
  Flame,
  Clock,
  CheckCircle2,
  XCircle,
  Radio,
} from 'lucide-react';

export function ChannelBadge({ source }: { source: string }) {
  const s = (source || '').toLowerCase();
  if (s === 'github_pr' || s === 'github pr') {
    return (
      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium bg-emerald-500/12 text-emerald-300 border border-emerald-500/25">
        <GitPullRequest className="h-3 w-3" />
        GitHub PR
      </span>
    );
  }
  if (s === 'github_issue' || s === 'github issue' || s === 'github' || s === 'github_repo') {
    return (
      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium bg-sky-500/12 text-sky-300 border border-sky-500/25">
        <CircleDot className="h-3 w-3" />
        GitHub
      </span>
    );
  }
  if (s === 'discord' || s === 'beeper_discord') {
    return (
      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium bg-indigo-500/15 text-indigo-300 border border-indigo-500/30">
        <MessageSquare className="h-3 w-3" />
        Discord
      </span>
    );
  }
  if (s === 'x' || s === 'beeper_x' || s === 'twitter') {
    return (
      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium bg-zinc-500/15 text-zinc-200 border border-zinc-500/30">
        <Radio className="h-3 w-3" />
        X
      </span>
    );
  }
  if (s === 'reddit' || s === 'reddit_subreddit' || s === 'reddit_keyword') {
    return (
      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium bg-orange-500/12 text-orange-300 border border-orange-500/25">
        <Flame className="h-3 w-3" />
        Reddit
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] font-medium bg-zinc-800 text-zinc-300 border border-zinc-700">
      {source}
    </span>
  );
}

export function StatusPill({ status }: { status: string }) {
  switch (status) {
    case 'resurfaced':
      return (
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-semibold bg-amber-500/15 text-amber-300 border border-amber-500/35">
          <Flame className="h-3 w-3" />
          唤醒重浮
        </span>
      );
    case 'snoozed':
      return (
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium bg-slate-500/15 text-slate-300 border border-slate-500/30">
          <Clock className="h-3 w-3" />
          已休眠
        </span>
      );
    case 'adopted':
      return (
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">
          <CheckCircle2 className="h-3 w-3" />
          已采纳
        </span>
      );
    case 'declined':
      return (
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium bg-rose-500/12 text-rose-300 border border-rose-500/25">
          <XCircle className="h-3 w-3" />
          已婉拒
        </span>
      );
    default:
      return (
        <span className="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium bg-[#5E6AD2]/15 text-[#A5B0FF] border border-[#5E6AD2]/35">
          <span className="h-1.5 w-1.5 rounded-full bg-[#7C88F5]" />
          待拍板
        </span>
      );
  }
}

export function ModuleTag({ module }: { module: string }) {
  return (
    <span className="inline-flex items-center rounded px-1.5 py-0.5 text-[11px] font-mono bg-[#181B22] text-[#9BA3B4] border border-[#262B36]">
      {module || 'core'}
    </span>
  );
}

export function formatShortTime(iso?: string | null): string {
  if (!iso) return '—';
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso.slice(0, 16);
    const pad = (n: number) => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  } catch {
    return iso.slice(0, 16);
  }
}

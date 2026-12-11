import { useEffect, useState } from 'react';
import { api } from '../api';
import type { ProjectAccessStatus, ProjectChannelAccess, ProjectGroup, ProjectPlatformAccess } from '../types';
import { ChannelBadge } from './Badges';

const statuses = {
  readable: { label: '可读取', className: 'text-emerald-300' },
  pending: { label: '待接入', className: 'text-amber-300' },
  reference: { label: '仅参考', className: 'text-[#A3ADC1]' },
};

const platformNames: Record<string, string> = {
  beeper: 'Beeper',
  web: '网站',
  slack: 'Slack',
  telegram: 'Telegram',
  youtube: 'YouTube',
};

function AccessLabel({ status, detail }: { status: ProjectAccessStatus; detail?: string | null }) {
  const { label, className } = statuses[status];
  return <span title={detail ?? undefined} className={`shrink-0 text-[11px] ${className}`}>{label}</span>;
}

function DiscordChannels({ channels }: { channels: ProjectChannelAccess[] }) {
  const byServer = new Map<string, ProjectChannelAccess[]>();
  for (const channel of channels) {
    const server = channel.server ?? '';
    const existing = byServer.get(server);
    if (existing) existing.push(channel);
    else byServer.set(server, [channel]);
  }

  return (
    <ul role="list" aria-label="Discord 服务器和频道" tabIndex={0} className="max-h-24 space-y-1 overflow-y-auto rounded pr-1 text-[11px] text-[#A3ADC1] focus-visible:outline-1 focus-visible:outline-[#5E6AD2]">
      {[...byServer].map(([server, entries]) => (
        <li key={server} className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
          {server && <span className="wrap-anywhere font-medium text-[#CFD6E4]">{server}</span>}
          {entries.map(({ name, status, detail, url }, index) => (
            <span key={`${name}:${url ?? ''}:${index}`} className="inline-flex min-w-0 items-baseline gap-1.5">
              {name !== server && <span className="min-w-0 wrap-anywhere">{name}</span>}
              <AccessLabel status={status} detail={detail} />
            </span>
          ))}
        </li>
      ))}
    </ul>
  );
}

export function ProjectAccessStrip({ project }: { project: ProjectGroup }) {
  const [result, setResult] = useState<ProjectPlatformAccess[] | 'unavailable' | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    api.getProject(project.slug, controller.signal).then(({ platform_access }) => {
      if (!controller.signal.aborted) setResult(platform_access ?? 'unavailable');
    }).catch(() => {
      if (!controller.signal.aborted) setResult('unavailable');
    });
    return () => controller.abort();
  }, [project]);

  const discord = Array.isArray(result) ? result.find(({ platform }) => platform === 'discord') : undefined;

  return (
    <section aria-label={`${project.name} 的平台访问状态`} className="w-full min-w-0 space-y-1.5 border-t border-[#1D2028] pt-2">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
        <span className="min-w-0 wrap-anywhere text-xs font-medium text-[#CFD6E4]">{project.name}</span>
        {Array.isArray(result) && result.length > 0 ? (
          <ul role="list" className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
            {result.map(({ platform, status, detail }) => (
              <li key={platform} className="inline-flex items-center gap-1.5">
                <ChannelBadge source={platformNames[platform] ?? platform} />
                <AccessLabel status={status} detail={detail} />
              </li>
            ))}
          </ul>
        ) : (
          <span role="status" className="text-[11px] text-[#A3ADC1]">
            {result === null ? '正在读取平台状态…' : result === 'unavailable' ? '平台状态暂不可用' : '还没有添加平台来源'}
          </span>
        )}
      </div>
      {discord && discord.channels.length > 0 && <DiscordChannels channels={discord.channels} />}
    </section>
  );
}

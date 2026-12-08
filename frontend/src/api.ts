import type {
  BriefingData,
  CommandHistoryItem,
  DiscoveryResponse,
  DraftItem,
  MemorySnapshot,
  MonitoredSource,
  ProjectGroup,
  SettingsData,
  SystemStatus,
  Topic,
} from './types';

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      msg = body.detail || body.message || msg;
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  return res.json() as Promise<T>;
}

export const api = {
  getStatus: () => req<SystemStatus>('/api/status'),
  getSettings: () => req<SettingsData>('/api/settings'),
  updateSettings: (payload: Partial<Record<string, string>>) =>
    req<{ ok: boolean; updated_keys: string[] }>('/api/settings', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  testDeepSeek: () =>
    req<{ ok: boolean; mode: string; model?: string; base_url?: string; error?: string }>(
      '/api/settings/test-deepseek',
      { method: 'POST' }
    ),

  startBeeperOAuth: () =>
    req<{ ok?: boolean; authorize_url?: string; error?: string }>('/api/beeper/oauth/start', {
      method: 'POST',
    }),
  beeperTriageChat: (chat_id: string, opts: { is_low_priority?: boolean; is_archived?: boolean }) =>
    req<{ ok: boolean; message: string }>('/api/beeper/triage-chat', {
      method: 'POST',
      body: JSON.stringify({ chat_id, ...opts }),
    }),
  beeperPushDraft: (chat_id: string, draft_text: string) =>
    req<{ ok: boolean; simulated?: boolean; chat_id?: string; message: string }>('/api/beeper/push-draft', {
      method: 'POST',
      body: JSON.stringify({ chat_id, draft_text }),
    }),
  listBeeperRooms: () =>
    req<{
      rooms: Array<{ id: string; title: string; description: string; isArchived: boolean }>;
      demo_chat_id: string;
      github_feed_chat_id: string;
      github_auto_push: boolean;
    }>('/api/beeper/rooms'),
  setupBeeperRooms: (payload?: {
    group_slug?: string;
    demo_title?: string;
    github_feed_title?: string;
    push_initial_github?: boolean;
  }) =>
    req<{
      ok: boolean;
      group?: ProjectGroup;
      demo_room: { ok: boolean; created?: boolean; chat_id?: string; title?: string; message: string };
      github_feed_room: { ok: boolean; created?: boolean; chat_id?: string; title?: string; message: string };
      initial_github_push?: { ok: boolean; pushed: number; skipped: number; message: string } | null;
    }>('/api/beeper/rooms/setup', {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    }),
  listProjectGroups: () =>
    req<{ active_group: ProjectGroup; groups: ProjectGroup[] }>('/api/groups'),
  createProjectGroup: (payload: {
    slug: string;
    name: string;
    description?: string;
    query_keywords?: string;
    activate?: boolean;
    setup_beeper_rooms?: boolean;
  }) =>
    req<{
      ok: boolean;
      group: ProjectGroup;
      rooms_setup?: any;
      groups: ProjectGroup[];
    }>('/api/groups', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  activateProjectGroup: (slug: string) =>
    req<{ ok: boolean; active_group: ProjectGroup; groups: ProjectGroup[] }>(
      `/api/groups/${encodeURIComponent(slug)}/activate`,
      { method: 'POST' }
    ),
  pushGitHubFeedToBeeper: (opts?: { limit?: number; force?: boolean; include_sandbox?: boolean }) =>
    req<{ ok: boolean; pushed: number; skipped: number; message: string }>('/api/beeper/github-feed/push', {
      method: 'POST',
      body: JSON.stringify(opts || {}),
    }),
  pushBriefingToBeeperDemo: () =>
    req<{ ok: boolean; chat_id?: string; message: string }>('/api/beeper/demo/push-briefing', {
      method: 'POST',
    }),
  focusBeeperChat: (chat_id: string, draft_text?: string) =>
    req<{ ok: boolean; message: string }>('/api/beeper/focus', {
      method: 'POST',
      body: JSON.stringify({ chat_id, draft_text }),
    }),

  listSources: () => req<MonitoredSource[]>('/api/sources'),
  addSource: (payload: {
    source_type: string;
    identifier: string;
    display_name: string;
    description?: string;
    url?: string;
    metadata?: Record<string, any>;
  }) =>
    req<MonitoredSource>('/api/sources', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  deleteSource: (id: number) =>
    req<{ ok: boolean }>(`/api/sources/${id}`, { method: 'DELETE' }),
  discover: (q = 'hypit') =>
    req<DiscoveryResponse>(`/api/discovery?q=${encodeURIComponent(q)}`),

  loadSandbox: () =>
    req<{ ok: boolean; inserted: number; total_sandbox_items: number; by_pool: Record<string, number> }>(
      '/api/sandbox/load',
      { method: 'POST' }
    ),
  runSync: () =>
    req<{ synced_sources: Array<{ source_type: string; identifier: string; fetched: number; inserted: number }>; inserted: number; errors: string[] }>(
      '/api/sync',
      { method: 'POST' }
    ),

  getBriefing: () => req<BriefingData>('/api/briefing'),
  listTopics: (params: {
    status?: string;
    module?: string;
    with_pr_only?: boolean;
    multi_channel_only?: boolean;
    sort_by?: string;
  } = {}) => {
    const qs = new URLSearchParams();
    if (params.status) qs.set('status', params.status);
    if (params.module) qs.set('module', params.module);
    if (params.with_pr_only) qs.set('with_pr_only', 'true');
    if (params.multi_channel_only) qs.set('multi_channel_only', 'true');
    if (params.sort_by) qs.set('sort_by', params.sort_by);
    return req<Topic[]>(`/api/topics?${qs.toString()}`);
  },
  actOnTopic: (
    topicId: number,
    payload: { action_type: string; channel: string; reason?: string; push_to_beeper?: boolean }
  ) =>
    req<{ ok: boolean; draft: DraftItem }>(`/api/topics/${topicId}/action`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  simulateSpike: (topicId: number) =>
    req<{ ok: boolean; resurfaced: boolean; status: string; resurface_note?: string }>(
      `/api/topics/${topicId}/simulate-spike`,
      { method: 'POST' }
    ),
  mergeTopics: (target_topic_id: number, source_topic_id: number) =>
    req<{ ok: boolean }>('/api/topics/merge', {
      method: 'POST',
      body: JSON.stringify({ target_topic_id, source_topic_id }),
    }),
  splitTopic: (topicId: number) =>
    req<{ ok: boolean; new_topic_id: number; original_topic_id: number }>(`/api/topics/${topicId}/split`, {
      method: 'POST',
    }),
  listDrafts: () => req<DraftItem[]>('/api/drafts'),
  submitSpotCheck: (rawMessageId: number, verdict: string, rationale = '') =>
    req<{ ok: boolean; new_pool: string; promotion_gate?: any }>(
      `/api/messages/${rawMessageId}/spot-check`,
      {
        method: 'POST',
        body: JSON.stringify({ verdict, rationale }),
      }
    ),

  getMemory: () => req<MemorySnapshot>('/api/memory'),
  createRule: (payload: {
    rule_key: string;
    rule_type: string;
    title: string;
    rule_text: string;
    pattern_keywords: string[];
    explicit_command?: boolean;
  }) =>
    req<{ promoted: boolean; rule: any }>('/api/memory/rules', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  promoteRule: (ruleId: number) =>
    req<{ ok: boolean }>(`/api/memory/rules/${ruleId}/promote`, { method: 'POST' }),
  rollbackRule: (ruleId: number) =>
    req<{ ok: boolean }>(`/api/memory/rules/${ruleId}/rollback`, { method: 'POST' }),
  mergeUsers: (primary_user_id: number, secondary_user_id: number) =>
    req<{ ok: boolean }>('/api/memory/users/merge', {
      method: 'POST',
      body: JSON.stringify({ primary_user_id, secondary_user_id }),
    }),
  createFact: (payload: { fact_key: string; category: string; content: string }) =>
    req<any>('/api/memory/facts', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  getCommandHistory: () => req<CommandHistoryItem[]>('/api/command/history'),
  sendCommand: (message: string) =>
    req<{ intent: string; reply: string; payload: Record<string, any> }>('/api/command', {
      method: 'POST',
      body: JSON.stringify({ message }),
    }),
};

export interface ChannelConnectionStatus {
  connected: boolean;
  accounts: number;
  handle: string;
  chat_count: number;
  note: string;
}

export interface ProjectGroup {
  id: number;
  slug: string;
  name: string;
  description: string;
  query_keywords: string;
  beeper_tag: string;
  demo_chat_id: string;
  github_feed_chat_id: string;
  is_active: number;
  created_at: string;
  updated_at: string;
}

export type ProjectAccessStatus = 'readable' | 'pending' | 'reference';

export interface ProjectChannelAccess {
  name: string;
  status: ProjectAccessStatus;
  server?: string | null;
  url?: string | null;
  detail?: string | null;
}

export interface ProjectPlatformAccess {
  platform: string;
  status: ProjectAccessStatus;
  channels: ProjectChannelAccess[];
  detail?: string | null;
}

export interface SystemStatus {
  beeper: {
    reachable: boolean;
    authenticated: boolean;
    base_url: string;
    discord_accounts?: number;
    x_accounts?: number;
    discord_status?: ChannelConnectionStatus;
    x_status?: ChannelConnectionStatus;
    matrix_available?: boolean;
    matrix_user_id?: string;
    ignored_wechat_count?: number;
    demo_chat_id?: string;
    github_feed_chat_id?: string;
    github_auto_push?: boolean;
    accounts?: Array<{
      accountID: string;
      network: string;
      channel: string;
      status?: string;
      user?: string;
      display_text?: string;
    }>;
    message?: string;
  };
  github: {
    authenticated: boolean;
    user?: string;
    source?: string;
    message?: string;
  };
  deepseek: {
    configured: boolean;
    base_url: string;
    model: string;
    last_error?: string | null;
  };
  reddit: {
    oauth_configured: boolean;
  };
  active_group?: ProjectGroup;
  project_groups?: ProjectGroup[];
}

export interface SettingsData {
  deepseek_api_key: string;
  deepseek_api_key_set: boolean;
  deepseek_base_url: string;
  deepseek_model: string;
  beeper_base_url: string;
  beeper_access_token: string;
  beeper_access_token_set: boolean;
  beeper_demo_chat_id: string;
  beeper_github_feed_chat_id: string;
  beeper_github_auto_push: string;
  github_token: string;
  github_token_set: boolean;
  reddit_client_id: string;
  reddit_client_secret: string;
  reddit_client_secret_set: boolean;
  snooze_mention_threshold: string;
  snooze_channel_threshold: string;
  promotion_gate_threshold: string;
  current_version_focus: string;
}

export interface MonitoredSource {
  id: number;
  source_type: string;
  identifier: string;
  display_name: string;
  description: string;
  url: string;
  enabled: boolean;
  last_synced_at?: string | null;
  metadata: Record<string, any>;
}

export interface DiscoveryItem {
  source_type: string;
  identifier: string;
  display_name: string;
  description: string;
  url?: string;
  monitored: boolean;
  monitored_id?: number | null;
  stars?: number;
  language?: string;
  recommended_reason?: string;
  channel?: string;
  matched_hypit?: boolean;
  is_low_priority?: boolean;
  is_archived?: boolean;
  unread_count?: number;
  metadata?: Record<string, any>;
}

export interface DiscoveryResponse {
  query: string;
  monitored_count: number;
  github: {
    repos: DiscoveryItem[];
  };
  reddit: {
    live_reachable: boolean;
    note: string;
    subreddits: DiscoveryItem[];
    keywords: DiscoveryItem[];
    live_posts: Array<{
      title: string;
      subreddit: string;
      url: string;
      author: string;
      created_at?: string;
    }>;
  };
  beeper: {
    authenticated: boolean;
    reachable: boolean;
    ignored_wechat_count: number;
    discord_status?: ChannelConnectionStatus;
    x_status?: ChannelConnectionStatus;
    accounts?: Array<{
      accountID: string;
      network: string;
      channel: string;
      status?: string;
      user?: string;
      display_text?: string;
    }>;
    message: string;
    chats: DiscoveryItem[];
  };
}

export interface TopicDimensions {
  evidence_completeness: {
    label: string;
    value: string;
    tags: string[];
    has_context: boolean;
  };
  independent_reach: {
    label: string;
    value: string;
    unique_users: number;
    channel_count: number;
    channels: string[];
    total_mentions: number;
    single_user_crosspost: boolean;
  };
  actionability_layer: {
    label: string;
    value: string;
  };
  objective_identity: {
    label: string;
    value: string;
    badges: string[];
    has_priority_user: boolean;
  };
  existing_asset_collision: {
    label: string;
    value: string;
    pr_numbers: number[];
    issue_numbers: number[];
  };
  pr_diff_fingerprint: {
    label: string;
    value: string;
    has_pr: boolean;
  };
  temporal_rhythm: {
    label: string;
    value: string;
  };
}

export interface TopicQuote {
  id: number;
  source_type: string;
  channel_name: string;
  chat_id: string;
  url: string;
  author_handle: string;
  author_display: string;
  canonical_user_id: number | null;
  is_priority_watch: boolean;
  title: string;
  content: string;
  triage_reason: string;
  triage_method: string;
  metadata?: Record<string, any>;
  created_at: string;
}

export interface RawBriefItem {
  id: number;
  source_type: string;
  channel_name: string;
  chat_id?: string;
  author_display: string;
  title: string;
  original_content?: string;
  triage_pool?: string;
  triage_reason: string;
  spot_check_verdict?: string;
  created_at: string;
}

export interface Topic {
  id: number;
  title: string;
  summary: string;
  module: string;
  status: string; // active | resurfaced | snoozed | adopted | declined
  snooze_reason?: string;
  snooze_until?: string;
  resurface_note?: string;
  linked_pr_numbers: number[];
  unique_users: number;
  channel_count: number;
  channels?: string[];
  dimensions: TopicDimensions;
  quotes: TopicQuote[];
  created_at: string;
  updated_at: string;
  last_activity_at: string;
}

export interface DraftItem {
  id: number;
  topic_id: number;
  channel: string;
  action_type: string;
  beeper_chat_id: string;
  content: string;
  pushed_to_beeper: number;
  beeper_push_status: string;
  created_at: string;
}

export interface BriefingData {
  project_slug?: string;
  generated_at: string;
  scanned_total: number;
  noise_blocked: number;
  noise_ratio_pct: number;
  support_faq_count: number;
  signal_messages: number;
  active_topics_count: number;
  resurfaced_count: number;
  snoozed_count: number;
  by_channel?: Record<string, { total: number; live: number; signals: number }>;
  faq_items: RawBriefItem[];
  noise_items: RawBriefItem[];
  borderline_spot_checks: RawBriefItem[];
  top_topics: Topic[];
}

export interface ReplyContextTab {
  view: string;
  label: string;
  count?: number | null;
}

export interface ReplyContext {
  view: string;
  title: string;
  markdown: string;
  comment_markdown?: string;
  tabs: ReplyContextTab[];
  question: string;
  related_topics?: Array<Pick<ReplyContextTab, 'view' | 'label'>>;
}

export interface ProceduralRule {
  id: number;
  rule_key: string;
  rule_type: string;
  title: string;
  rule_text: string;
  pattern_keywords: string[];
  version: number;
  status: string; // active | candidate | superseded | rolled_back
  correction_count: number;
  promotion_threshold: number;
  diff_summary: string;
  created_by: string;
  created_at: string;
}

export interface CanonicalUser {
  id: number;
  display_name: string;
  aliases: Array<{ channel: string; handle: string }>;
  role_badges: string[];
  adopted_count: number;
  noise_count: number;
  is_priority_watch: number;
  valid_from: string;
  invalidated_at?: string | null;
}

export interface SemanticFact {
  id: number;
  fact_key: string;
  category: string;
  content: string;
  valid_from: string;
  invalidated_at?: string | null;
  source: string;
}

export interface EpisodicCase {
  id: number;
  raw_message_id?: number | null;
  sample_text: string;
  channel: string;
  original_pool: string;
  founder_verdict: string;
  rationale: string;
  tags: string[];
  created_at: string;
}

export interface MemorySnapshot {
  procedural: ProceduralRule[];
  semantic_users: CanonicalUser[];
  semantic_facts: SemanticFact[];
  episodic: EpisodicCase[];
}

export interface CommandHistoryItem {
  id: number;
  role: 'user' | 'assistant';
  message: string;
  intent: string;
  action_payload: Record<string, any>;
  created_at: string;
}

export interface CommandCompletion {
  insert: string;
  display: string;
  desc: string;
  submenu?: boolean;
  latency?: string;
}

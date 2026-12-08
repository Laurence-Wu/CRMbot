# Signal-First CRMbot — GPT Demo Production Handoff Doc

> **给 GPT / 视频制作助手的完整交接文档**：可直接将本文件 + `demo/beeper_shots/` 下的 5 张真实 Beeper Desktop 截图一并交给 GPT，让其生成配音脚本、分镜剪辑、宣传片或交互式 Demo。

---

## 1. 产品定位（核心卖点）

- **不是又一个独立网页后台**，而是一个**直接挂载在 Beeper Desktop 里的无头自治 Agent（Beeper-Native Headless Agent）**。
- **三源合一（Tri-Channel Unified Pipeline）**：把 **GitHub (`hypit-ai/hypit`)**、**X (`@hypitai`)** 和 **Discord (`Hypit` 官方社区 + Beeper Discord)** 合并到同一条信号管道中，做三池初筛（噪音拦截 / FAQ 剥离 / 有效信号）与 One-ID 跨渠道去重。
- **零黑盒 AI 打分**：绝不输出模糊的“AI 评分 87 分”，只展示 **7 项客观维度**（证据完整度、独立影响广度、可处理层级、客观身份证明、与现有资产碰撞、PR 代码改动指纹、时间节奏特征）。
- **Safe-by-Default 安全边界**：
  - 绝不自动向外部 Discord / X 联系人发送消息，所有拟稿只写入 **Beeper 原生输入框草稿箱**，由创始人人工确认发送。
  - 所有简报与 GitHub 推送严格隔离在项目专属房间（如 `u.hypit` 标签下的 `[hypit] Demo Room` 和 `[hypit] GitHub PR & Issues`）。
  - 严格忽略 WeChat 账号与会话。

---

## 2. 已采集的真实 Beeper Desktop 截图素材（可直接上传给 GPT）

所有截图均通过 macOS `screencapture` + Beeper Local API (`/v1/focus`) 从**真实运行中的 Beeper Desktop (v4.3.386)** 窗口直接截取，目录位于 `CRMbot/demo/beeper_shots/`：

| 序号 | 文件名 | 画面内容 | 建议讲解重点 |
|---|---|---|---|
| 01 | `01_beeper_demo_commands.png` | `[hypit] Demo Room` 中发送 `/sources` 与 `/status`，Agent 5 秒内自动回执 | 展示无需打开网页，直接在 Beeper 聊天框里管理 GitHub + X + Discord 监控源 |
| 02 | `02_beeper_demo_briefing.png` | `[hypit] Demo Room` 收到的真实跨渠道每日去重简报（`#904`） | 展示三池初筛漏斗（37 条扫描 → 拦截噪音 4 条、剥离 FAQ 4 条 → 聚合 13 个独立议题） |
| 03 | `03_beeper_safe_draft.png` | `[hypit] Demo Room` 底部原生输入框已预填 Agent 生成的回复草稿 | 强调 **Safe-by-Default**：只写原生草稿箱，绝不自动外发，创始人一键微调发送 |
| 04 | `04_beeper_github_feed.png` | `[hypit] GitHub PR & Issues` 专属频道的实时推送流 | 展示 GitHub 高信号 Issue / PR 独立分流，与日常聊天互不干扰 |
| 05 | `05_beeper_github_card.png` | 单条 GitHub Issue/PR 过滤卡片详情（含仓库、作者、归并议题、直达链接） | 展示结构化卡片如何帮创始人在 Beeper 内 3 秒判断优先级 |

---

## 3. 真实实时数据快照（用于旁白 / 字幕）

- **当前项目组**：`hypit`（Beeper 标签：`u.hypit`）
- **监控源（5 个已启用）**：
  1. `github_repo`: `hypit-ai/hypit`（32,637 stars · 实时拉取 7 条 Issue + 6 条 PR）
  2. `x_handle`: `@hypitai`（3,127 followers · 185 posts · 实时拉取 5 条最新动态）
  3. `discord_server`: `Hypit Official Discord`（Guild ID `1534424077157138452` · 564 成员 / 53 在线）
  4. `beeper_x`: `auto`（Beeper X DMs 自动监听）
  5. `beeper_discord`: `auto`（Beeper Discord 42 个会话关键词监听，已忽略 WeChat）
- **当前简报数字**：总扫描 **37** 条 · 拦截噪音 **4** 条 · 剥离 FAQ **4** 条 · 有效信号 **29** 条 · 活跃去重议题 **13** 个。
- **Beeper 原生指令集**：`/status`、`/sources`、`/watch <x|discord|github|reddit> <handle>`、`/unwatch <id>`、`/sync`、`/briefing`、`/topics`、`/draft <topic_id> [adopt|snooze|decline|clarify]`、`/snooze <topic_id>`、`/group [slug]`。

---

## 4. 建议直接发给 GPT 的 Prompt（复制即用）

```text
请基于我上传的 5 张真实 Beeper Desktop 截图和这份 Handoff 文档，为我们的产品「Signal-First CRMbot」制作一份 45-60 秒的产品 Demo 脚本（含中英文双语字幕、配音稿、画面缩放/高亮标注建议）。

核心要求：
1. 全程强调「Zero Extra Web UI」——它是一个直接插在 Beeper 里的无头 Agent，所有操作都在 Beeper 聊天窗口里完成。
2. 重点突出 3 个瞬间：
   - 在 [hypit] Demo Room 发送 /sources 和 /status 实时管理 GitHub + X (@hypitai) + Discord 三源；
   - 跨渠道去重简报（零黑盒 AI 打分，只给 7 项客观维度）；
   - Safe-by-Default：回复草稿直接预填在 Beeper 原生输入框，绝不自动外发。
3. 风格克制、极客、创始人视角，节奏紧凑。
```

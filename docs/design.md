# 记忆型每日简报 Agent · 设计稿 v0.2（2026-12-12）

> v0.2 改动（12-12 17:18 zoey 定范围）：简报四块 = 天气、附近有趣的事、你关心的话题（来自记忆，替代泛泛的“今日话题”）、宠物管理。MBTI 口吻暂不做，留作 v2 候选。

> Merry Shipmas · 主赛道 Fetch.ai「Get your agent hired」+ Nebius「Run it on open models」power-up
> 截止：2026-12-19 23:59 PT = 北京时间 2026-12-20 15:59
> 状态：草稿，等 zoey 拍板。批准前不写代码、不建仓库、不注册、不花钱。

## 1. 一句话

在 ASI:One 里聊天的每日简报 agent：**它记得你说过的事**（城市、计划、过敏、喜好、朋友生日），每次问「今天怎么样」时，结合实时天气、附近活动和今日话题，给出**只对你成立**的提醒。

示例 prompt（提交用）：`I'm in Singapore with my corgi Mochi — what should we watch out for today?`
示例回复要点：「周六 7–10 点 32°C、午后 2 点起雷阵雨 → 早点出发、带水；你说过对花粉过敏，今天花粉指数高；你朋友 Amy 周日生日，附近周六晚有圣诞市集可以顺便挑礼物。」

为什么不是「通用聊天包装」：每轮都有真实外部调用（Open-Meteo 天气/空气质量、Tavily 实时搜索）+ 有状态的个人记忆，通用助手给不出。

## 2. 名字（待定）

回复首行要打印 agent 名字。已定 **Remy**（12-12）。

## 3. 架构

```
ASI:One ──Chat Protocol──► Agentverse mailbox ──► agent.py（VPS 常驻，systemd）
                                                   │ ① 立即回 ChatAcknowledgement
                                                   │ ② 路由意图（规则优先，零 LLM）
                                                   │ ③ 并行取数（asyncio.gather，各自超时）
                                                   │    ├ memory.db 读取（SQLite，ms 级）
                                                   │    ├ Open-Meteo 地理编码 + 预报 + 空气质量
                                                   │    ├ Tavily：附近活动
                                                   │    └ Tavily：今日话题
                                                   │ ④ Nebius 一次调用合成简报（≤8s）
                                                   │ ⑤ 发回 ChatMessage（含运行徽章）
                                                   │ ⑥ 后台：Nebius 二次调用抽取新记忆 → 写库（不占回复时间）
                                                   └ ⑦ fetch_users_ping 遥测（非阻塞）
```

基于 `nerdconf/shipmas-starter/fetch-agent/`：保留它的 ack、15s `asyncio.wait_for` 守卫、遥测、llm_client；把 `run_specialist_task()` 换成我们的流水线，把它的进程内对话历史换成持久化记忆。

### 意图（规则匹配为主）
| 意图 | 触发例 | 做什么 |
|---|---|---|
| brief | 今天怎么样 / what should I know today / 带地点或计划的问题 | 全流水线 |
| remember | remember that… / 我对花生过敏 / Amy 生日 12-20 | 只写记忆，回一句确认（不调外部） |
| recall | 你记得我什么 | 列出全部记忆（分类、可删） |
| forget | 忘掉 X / forget everything | 删除并确认 |
| pet | 「Mochi 今天打了疫苗」「Mochi 吃什么」「遛狗几点合适」 | 记录/查询宠物事项，结合天气给遛狗时段 |
| onboarding | 第一次来、没有城市 | 一句话问城市，同时给一个默认城市的示范简报 |

一条消息既有新信息又问简报时（如示例 prompt），先同步用规则抽出城市/日期，走 brief；完整抽取放后台。

## 4. 记忆模型与隐私

### 存储
- SQLite 单文件 `data/memory.db`（VPS 本地，WAL 模式），每日备份一份。
- 用户键：`uid = HMAC-SHA256(MEMORY_KEY, sender_address)`，库里**不存原始 agent 地址**。
- 表 `facts`：`uid, kind, subject, value, date(可空), source_text(截断), created_at, expires_at, pinned`
  - kind：`home_city` / `plan`（带日期）/ `allergy_health` / `preference` / `interest`（关心的话题）/ `person`（人+生日/喜好）/ `routine` / `pet`
- 表 `pets`：`uid, name, species, breed, birthday, notes`；表 `pet_events`：`pet_id, type(vaccine/deworm/vet/grooming/med/food), last_date, interval_days, next_due, note`。到期计算全部用代码，不靠 LLM。
  - `plan` 过期日 = 计划日期 +1 天，自动失效；其他默认长期保存。
- 表 `turns`：只留最近 6 轮摘要（给 LLM 上下文），7 天清理。

### 抽取
- 后台 Nebius 调用，输出 JSON `{"upsert":[...], "delete":[...]}`，严格 schema 校验，失败就丢弃不写。
- 冲突：同 kind+subject 新的覆盖旧的（「我搬到东京了」覆盖旧城市）。
- 召回不走 LLM：按「今天/明天有效的 plan + 城市 + allergy + 本周内生日 + 与搜索结果相关的 preference」用代码挑，最多 8 条进 prompt。

### 让记忆「看得见」（这是记忆点 20 分的抓手）
- 每条简报末尾一个小节 `🧠 Used from memory:` 列出这次用到的记忆，每条一行。
- `forget <编号>` 直接删。用户永远能看到、能删、能清空。

### 隐私边界
- 只记用户主动说的；健康类（过敏）只在用户明说时记，回复里会确认「记下了，随时可以说 forget」。
- 不对外分享、不跨用户、日志不写原文（只写长度和耗时，沿用 starter 做法）。
- Agentverse 描述里写清楚：存什么、怎么删。

## 4.5 宠物管理（v0.2 新增）

- 记什么：宠物名字、种类/品种、生日；疫苗、驱虫、看病、洗护、用药的最近日期和周期；饮食禁忌（如“不能吃鸡肉”）。
- 怎么用：
  - 天气 × 宠物：按小时气温、降水、UV 算出今天适合遛的时段；高温时提示路面烫脚（按气温和日照估算，标注是估算）。
  - 到期提醒：简报里列 7 天内到期的事项；没到期不提。
  - 附近：有宠物时，附近活动的 Tavily 查询加上 pet-friendly。
- 先问再记（12-12 zoey 定）：用户聊到宠物而库里还没有这只宠物时，不自动建档，只在回复末尾轻轻带一句，例如「要不要我记下 Mochi 的疫苗和驱虫日期？以后到期会提醒你。」
  - 同一只宠物只问一次；用户说不用或没接话，就记一个 `declined` 标记，之后不再问，直到用户自己提。
  - 用户同意后才建档；喂食、体重等更细的记录同样等用户开口再记。
- 边界：不做医疗判断，症状类问题只建议联系兽医。
- 主动推送提醒（每天早上发）在 ASI:One 能否收到未验证，v1 只在用户来聊时带上。

## 5. 工具与延迟预算（SLA：20s 硬线，15s 守卫，目标 P95 ≤ 10s）

| 步骤 | 来源 | 超时 | 预估 | 失败降级 |
|---|---|---|---|---|
| ack | 本地 | — | <0.1s | — |
| 记忆读取 | SQLite | 0.5s | 10ms | 当作新用户 |
| 天气 | Open-Meteo geocoding + forecast（小时级：气温、降水概率、风、UV）+ air-quality（PM2.5、花粉，花粉覆盖有限） | 4s | 0.5–1.5s | 跳过天气段，注明 |
| 附近活动 | Tavily search（`events in <city> this weekend`，topic=general，max 5） | 6s | 2–4s | 跳过该段 |
| 你关心的话题 | Tavily search（topic=news，days=1，query 由记忆里的 interest 拼成，最多 2 个话题；没有 interest 时用城市新闻） | 6s | 2–4s | 跳过该段 |
| 宠物 | 本地 pets/pet_events + 上面同一份天气数据（不额外请求） | — | ms | 无宠物则不显示 |
| 合成 | Nebius Token Factory，`NEBIUS_MODEL_ID` 选实测最快的在用模型，max_tokens≈500 | 8s | 2–5s | 用模板把原始数据直接排版输出（无 LLM） |
| 抽取记忆 | Nebius（后台） | 12s | — | 丢弃 |

三个外部取数并行，最长约 4s；加合成 ≤8s → 总时长 ≈ 6–12s。任何一步超时都不拖整体，最坏走模板兜底，保证 15s 内一定有结构化回复。

### Nebius 运行证明
- 回复末尾一行徽章：`⚡ <model-id> | <latency> ms | <tok/s> tok/s | <in>/<out> tokens`，数值全部来自本次真实响应的 usage 和计时。
- 公开仓库里 `.env.example` 写明 `NEBIUS_BASE_URL=https://api.tokenfactory.nebius.com/v1` 和 `NEBIUS_MODEL_ID`。
- 12-13 实测 2–3 个候选模型的 TTFT 和 tok/s，选一个写进 .env，README 里贴测量结果。

### 回复格式（结构化）
```
**Remy · Daily brief for Singapore · Sat 19 Dec**
☔ Weather — …（只写需要注意的：几点下雨、多热、UV、空气）
🎯 For your plans — …（结合记得的计划/过敏给建议）
🐾 Mochi — 适合遛狗的时段（避开高温/下雨/路面过热）、近期到期事项（如“驱虫还有 3 天”）
📍 Nearby — 2–3 条，带链接（有宠物时优先宠物友好活动）
📰 Your topics — 你说过关心的话题，各 1–2 条，带链接
🧠 Used from memory — …
⚡ model | ms | tok/s | tokens
```
语言跟随用户（中文问中文答），评委多数用英文，示例 prompt 用英文。

## 6. 部署与常驻

- 资源：一个常驻 Python 进程，内存估计 100–200 MB，空闲几乎不占 CPU（推理在 Nebius 远端）；SQLite 很小；流量只有 API 调用，可忽略。只需出站网络，不用开端口、不用域名。
- zoey 12-12 定：不放 huawei-sing（Threadloom 那台），换别的服务器。定为 **zouter-jp**（日本，IP 干净，Hark key 已授权；12-12 实测：Debian 13、1 核、967 MB 内存约 410 MB 可用、swap 已用 ~250 MB、磁盘余 11 GB、系统 Python 3.13；在跑 sing-box 和 buddy-weixin「小林 · 微信通道」（她说没在用））；不选 dmit（IP 常被 Cloudflare 挑战，可能影响 Agentverse/Tavily）、ecs-4683（按流量计费，且是代理/DNS 主力）、oracle-tokyo（跑量化）、tencent-bj（大陆出站不稳）。
- `systemd` 常驻 + `Restart=always`，Python venv。
  - 不推荐：Render/Railway 免费档（会休眠）；Agentverse Hosted（存储和第三方库受限）。
- 密钥：`.env` 只在服务器上（AGENT_SEED、NEBIUS_API_KEY、TAVILY_API_KEY、MEMORY_KEY、MS_PROJECT_ID、MS_INGEST_KEY），不进仓库。
- 健康：每 10 分钟 cron 自测一次（本地调用 `--local-test`，不计遥测），连续 2 次失败邮件/通知我；日志只记耗时和错误类型。
- 备份：每日把 memory.db 拷一份，保留 7 天。
- Hark 的 SSH key 已在 zouter-jp 上（from=100.80.67.26）。

## 7. 仓库

- 新建公开仓库（Nebius 要求），建议 `jiusilab/remy-agent`，MIT。
- 从 shipmas-starter `fetch-agent/` 起步，提交历史从第一天开始记录（「本周进展 40 分」靠 commit + 版本日志证明）。
- **不复用 Threadloom 代码**，记忆模块新写（约 200 行，结构简单很多），避免披露和移植成本；只借思路，在提交里写一句「设计思路受作者另一项目启发，代码本周新写」。

## 8. 提交清单

- [ ] Agentverse 上的 `agent1q...` 地址 + profile URL（README/描述写清用途和示例 prompt）
- [ ] 直链 `https://asi1.ai/ai/<handle>` 能直接打开本 agent（不落到通用助手）
- [ ] 一行示例 prompt，20s 内完成真实任务
- [ ] 回复首行打印 agent 名字
- [ ] `fetch_users_ping.py` 遥测接通（MS_PROJECT_ID / MS_INGEST_KEY 从 /ms/build 拿）
- [ ] 公开 GitHub 仓库，显式调用 Token Factory + `NEBIUS_MODEL_ID`
- [ ] 回复里的真实徽章（模型 | ms | tok/s）
- [ ] 2/2/1：评别人 2 个（每个 ≥2 分钟）、收 2 条、按反馈发 1 次更新并写明改了什么
- [ ] 至少 2 个版本（v1 12-13/14，v2 按反馈）
- [ ] zoey 本人：连 ASI:One、封 Letter to Santa、在 app 里选主赛道 + Nebius power-up、最后点提交

## 9. 真实外部用户（20 分）

同赛者、测试者、投票者不算，得找圈外人：
- 朋友/同事各发直链 + 一句示例，请他们连用 2–3 天（记忆的价值要靠第二次来才显现）。
- @JIUSILAB 发一条帖子（草稿给你看过再发）。
- 简报里加一句「明天再来，我会记得你今天说的」，促回访。
- 遥测只统计人数；回访次数我们自己在库里按 uid 计数（只计数，不看内容）。

## 10. 7 天排期

| 日期 | 做什么 | 谁 |
|---|---|---|
| 12-12 六 | 设计稿定稿；**注册空壳**：生成固定 AGENT_SEED → register_stub 打印地址 → 在服务器上跑 starter 原版 → Inspector 连 mailbox → Agentverse 填名字和描述，开始 8–24h 索引 | Hark 做；连 mailbox/Agentverse 登录可能要你点一下 |
| 12-13 日 | 建仓库；Nebius 测速选模型；天气 + Tavily 并行流水线 + 模板兜底；v1 无记忆版上线（先保证能用） | Hark；你连 ASI:One、封信、选赛道 |
| 12-14 一 | 记忆 v1：SQLite、remember/recall/forget、后台抽取、「Used from memory」；遥测接通；发 v1 版本 | Hark |
| 12-15 二 | 直链实测、延迟压测（20 次，记 P50/P95）；开始找外部用户；去评 2 个别人的作品 | Hark 压测；你评审、找朋友 |
| 12-16 三 | 收反馈；宠物管理（档案、到期事项、遛狗时段）；记忆细节（计划过期、生日提醒、冲突覆盖）；Fetch 每日任务保温 | Hark |
| 12-17 四 | 按反馈出 v2（满足「1 change」），写明改动；README/Agentverse 描述完善 | Hark |
| 12-18 五 | 缓冲：修 bug、补用户、截图和演示文本 | 一起 |
| 12-19 六 | 提交材料准备好，你在北京时间 12-20 白天前点提交（最晚 15:59） | 你 |

## 11. 成本

- Open-Meteo：免费免 key。
- Tavily：每次简报 2 次 search；开跑前看一眼你账号剩余额度（未核实具体额度）。
- Nebius：自付。按每次简报 ~2k tokens、两次调用估，几百次测试也只是几美元量级（具体按所选模型价格实测）。**之前你说过信用额度没到账时调用会扣卡**，开跑前请确认一下。
- 服务器：用现有 VPS，零新增。

## 12. 风险

| 风险 | 对策 |
|---|---|
| 索引慢，直链落到通用助手 | 今天/明天注册；先用 agent1q 地址测；描述写清 |
| 进程掉线 = 取消资格 | systemd + 10 分钟自测告警 |
| 被判「通用问答包装」 | 每次简报必有真实 API 调用，回复里带来源链接和徽章 |
| ASI:One 能否接收 agent 主动推送（每天早上发简报）未验证 | v1 只做「问就答」；有空再试主动推送，不作为卖点承诺 |
| 花粉等数据部分城市没有 | 有就写，没有不提，不编 |
| 隐私顾虑 | 可见、可删、不存原始地址 |

## 13. 待 zoey 决定

1. ~~名字~~：Remy（已定）
2. ~~部署~~：zouter-jp（已定）。内存偏紧，是否停掉 buddy-weixin 由她决定。
3. Nebius 额度/扣卡情况，能否开始实测调用。
4. 仓库名 `jiusilab/remy-agent` + MIT 可以吗？

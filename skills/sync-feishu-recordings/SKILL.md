---
name: sync-feishu-recordings
description: 从飞书智能纪要与妙记入口发现新录音，增量保存完整逐字稿并生成会议、交流或授课整理页；飞书自动纪要不默认存入知识库。用户要求“同步录音豆”“同步飞书最新对话”“检查智能纪要或妙记列表”“同步新录音”，或提供智能纪要列表、/minutes/me 列表链接时使用；已知单条妙记只下载用 feishu-fetch，已知单条妙记或 Docx 正式入库用 meeting-ingestion。
---

# Sync Feishu Recordings

遵守[公共契约](../_shared/knowledge-base-contract.md)。本 Skill 只负责双源发现、精确查重、排队和交接；正式原稿、结构化页面与实体传播由 meeting-ingestion 负责。

## 固定语义

- 用户约定：“同步录音豆”是保存完整逐字稿，并由 Agent 基于逐字稿生成一份会议、交流或授课整理页。不默认保存飞书自动纪要全文；不将范围缩小为标题含 soundcore Work 的录音。
- 例外：录音开头明确声明是临时想法的，由 meeting-ingestion 的“临时想法分流门”存为一篇受保护随记，不生成逐字稿和整理页。发现阶段只有元数据，不按标题或时长预判，也不因录音短而跳过；分流只在取得逐字稿后发生。

- 每次同时查询飞书智能纪要 Docx 与当前用户拥有的妙记。任一列表 URL 只触发同步；列表发现始终使用 CLI，不用浏览器抓取页面。
- 双源发现只用于找到录音、确定关联编号和来源元数据，不要求双份纪要入库。飞书摘要可临时用于查漏；先完整阅读逐字稿并独立整理，再对照摘要，差异回到原话核对。摘要缺失不阻塞整理。
- 两条来源互补：智能纪要缺失或额度不足不阻塞妙记；原生 Transcript 缺失、明确截断或完整性校验失败时进入录音与 ASR 兜底。
- Agent 使用 `.local/sync-feishu-recordings/sync-ledger.json` 保存每条已完成记录的远端唯一标识、两条来源的远端创建时间、正式逐字稿哈希与本地链路；智能纪要和妙记水位分别取账本中 `ai_note_create_time` 与 `minute_create_time` 的最大值，只处理各自水位之后的记录。
- 每次发现前必须用账本逐条复核本地受保护逐字稿哈希、字节数和结构化页面。新记录不要求智能纪要快照；账本已登记的历史快照继续校验，缺失、改动或断开来源链接时停止，不自动删除或补造。账本与本地完整链不一致时停止，不得仅因账本存在就视为已同步。
- 禁止用一条来源的水位代替另一条来源；某分支没有独立可验证水位时只标记该分支不可用，另一分支继续。
- 按 minute_token、note_id、Docx 中明确妙记链接的顺序合并；不得根据标题、日期、关键词或正文相似度合并。
- 队列项目使用 ai_note_only、minutes_only 或 ai_note_and_minutes 标明来源状态。
- 用户明确指定某条记录永远无需处理时，将其规范 item_key 写入 Agent 配置 `.local/sync-feishu-recordings/user-exclusions.json`；后续发现按精确远端标识跳过，不得把该规则写入知识库，也不得按标题、日期或正文近似排除。
- 逐字稿完整性以远端明确的额度截断/不可用状态、Manifest 与字节数/哈希校验，以及用户明确确认的发言遗漏为依据。录音时长与最后发言时间戳的差值仅用于核查，不能单独判为截断或触发录音下载与 ASR；忘关录音、尾部静音及零散背景声允许没有文字。没有明确截断证据时继续使用校验通过的原生稿，不凭正文长短或尾部空档猜测。
- 明确截断的原生逐字稿只可作为进程内检测材料，不写入候选临时目录、不进入正式来源，也不与外部 ASR 结果拼接；检测完成后删除其项目级临时副本。

## 开始前

1. 解析 brain_root，读取公共契约、meeting-ingestion、lark-shared、lark-drive、lark-doc、lark-note、lark-minutes 与 lark-vc/references/vc-domain-boundaries.md。
2. 验证 lark-cli 用户身份。缺少授权时按 lark-shared 使用最小只读 scope 的 split-flow。
3. 读取并验证同步账本。空知识库首次同步要求使用者明确起始日期，以 `--start-from YYYY-MM-DD` 或 setup 保存的配置启动；该起点只作为查询下界，未同步记录不伪装成账本成果。已有完整本地链可选择下面的初始化方式，不覆盖既有账本：

~~~bash
python3 "${agent_root}/skills/sync-feishu-recordings/scripts/discover_feishu_records.py" \
  --vault-root "${brain_root}" \
  --initialize-ledger
~~~

4. 不读取飞书“笔记”页签，不修改任何飞书资源。

## 发现与续跑

~~~bash
python3 "${agent_root}/skills/sync-feishu-recordings/scripts/discover_feishu_records.py" \
  --vault-root "${brain_root}"
~~~

搜索未完成时重复运行：

~~~bash
python3 "${agent_root}/skills/sync-feishu-recordings/scripts/discover_feishu_records.py" \
  --vault-root "${brain_root}" \
  --resume
~~~

队列固定写入 Agent 配置 `.local/sync-feishu-recordings/sync-queue.json`，不得写入知识库。妙记查询超过 30 天时自动拆窗；两边分页位置、固定查询结束时间和错误分别持久化。已有待下载、待转录、待登录或待确认项目不得阻止新一轮远端发现；新窗口保留所有未完成项目，按规范远端标识精确合并新结果，并保持原有交接状态。只有上一窗口分页尚未完成时要求使用 `--resume`，不得覆盖未完成分页。任一来源可用时继续另一来源；两边都不可查询才全局阻塞。

账本中的本地完整链必须满足：

- 原始来源中的完整逐字稿字节数与 SHA-256 有效；
- 会议、交流或授课页通过 derived_from 关联该原稿；
- 远端标识来自 minute_token、feishu_minute_token、note_id、doc_token，或明确的 /minutes/<token> 来源 URL。

临时想法录音的本地完整链是一篇 `source: 飞书录音`、`protected: true` 且 `source_url` 指向该录音的随记。账本记录带 `route: personal_thought`，`local_transcript_path` 指向随记，`transcript_sha256` 与 `transcript_bytes` 校验随记正文，`local_structured_path` 为空。

只有全部分页完成后才能下载和分析队列项目。

## 队列执行

1. 按时间、item_key 顺序处理 pending 项。
2. 先复核本地完整链。`reused` 项禁止下载媒体或提交 ASR；ai_note_and_minutes 与 ai_note_only 使用 Docx 入口交给 meeting-ingestion，普通 minutes_only 使用妙记 URL。
   `operation: refresh_source_metadata` 直接复核已有逐字稿与整理页后，使用下方 `--mark ... --item-status reused` 更新 Agent 账本中的远端编号、来源 URL 和两条水位；无需下载全文、生成快照、修改原稿或再次确认说话人。旧队列中的 `enrich_smart_note` 会转为该操作。其他 `reused` 项也按此命令记录新发现的来源元数据。
3. 原生 Transcript 完整时绝不调用 ASR。原生 Transcript 缺失、明确截断、正文为空或 Manifest/字节数/SHA-256 校验失败时，停止保存该残稿，使用 minute_token 对应的妙记录音；没有妙记录音时才使用 Docx 中明确标注的录音附件。上游已经确认逐字稿不全时向 meeting-ingestion 传 `--skip-native-transcript`，不得重复下载残稿；状态未知时才临时读取原生稿做完整性检测。
4. 妙记录音先通过 `lark-cli minutes +download --url-only` 取得一天内有效的官方签名 URL，再把该 HTTPS URL 显式交给 `audio-transcription`。下载与转写 Bundle 只写入知识库 `.临时`；Manifest 不保存签名 query。录音不可下载时标为 `partial`，不得用残稿冒充完整稿。
5. 用户已经指定 Provider 与模式时直接沿用，不重复询问。未提供时，在下载录音和提交 ASR 前按整批只询问一次：单人/硅基流动或多人/阿里云；确认前状态为 `awaiting_transcription_confirmation`。阿里云任务保存 Bundle 与 task_id，续跑只使用 `--resume`，不得重复提交。
6. 取得完整逐字稿后先运行 meeting-ingestion 的“临时想法分流门”。命中 `personal_thought` 的项目直接发布为随记，再按第 9 步标记 `completed`，不进入说话人确认；`needs_confirmation` 与说话人候选一起放进本批确认。其余项目继续处理，统一展示内容概览与说话人候选，再暂停一次等待整批确认。
7. 未分流的项目在用户确认后交给会议、交流或授课类型门完成正式写入、Frontmatter 校验、传播验证和临时产物清理。默认只保存受保护逐字稿与一份整理页；`derived_from` 关联正式逐字稿，不创建飞书自动纪要页或悬空 Wiki 链接。来源 URL、录音时间、`minute_token`、`note_id`、`doc_token` 按实际可得信息保留，不因省略摘要而丢失。
8. 已入库 minutes_only 后新出现同 minute_token 智能纪要时，只刷新 Agent 同步账本中的来源元数据与水位，不补摘要全文、不改已有整理页。只有用户明确要求保存手工补充或确认过的飞书纪要时，才按指定范围另存，并与已有原件查重。
9. 使用规范 item_key 更新状态：

~~~bash
python3 "${agent_root}/skills/sync-feishu-recordings/scripts/discover_feishu_records.py" \
  --vault-root "${brain_root}" \
  --mark 'minute:<minute_token>' \
  --item-status completed \
  --message '<入库回执摘要>'
~~~

`completed` 与 `reused` 都必须在本地完整链验证通过后原子更新 Agent 同步账本；已有完整链只补来源元数据时将示例的 `--item-status completed` 改为 `--item-status reused`。两条水位来自账本记录的远端创建时间，不依赖保存摘要全文，也不由会议发生时间反推。

允许状态为 pending、staged、awaiting_browser_login、awaiting_transcription_confirmation、awaiting_speaker_confirmation、completed、reused、partial、blocked。

## 完成门

- 两条来源均已完成搜索或明确记录单源不可用，且至少一条来源搜索成功。
- 所有 pending、staged 和待确认项已清空。
- completed 已通过正式入库传播验证；reused 已重新验证完整链路。
- 所有来源都必须在正式原稿、结构化页面和传播反链验证后删除项目级内容型临时产物，包括为定位录音或查漏取得的飞书摘要全文与临时快照；`external_asr` 还必须确认录音原件、转码切片及整个 ASR 临时 Bundle 均已删除，才允许 completed。失败或待确认项目保留恢复材料，不执行清理。
- 正式受保护原稿是逐字稿唯一长期副本；不得在 Agent 仓库、下载目录或其他非规范路径保留逐字稿副本。同步水位与完成校验状态可以保留，但不得夹带录音、逐字稿或 Provider 响应正文。
- Transcript 和录音都不可用、转录失败或正式入库失败时保持 partial，不得报告完成。
- Agent 队列与知识库 `.临时` Bundle 都不推进水位；只有正式完整链进入下次本地基线。
- 队列不承担长期记账；完成记录必须进入 Agent 同步账本，永久排除项继续由独立的 Agent 排除配置维护。

## 边界

- 无既有完整链时使用已明确提供的首次起点；两者皆无则停止，不自动全历史扫描。
- 智能纪要 AI Summary 只能在独立整理后辅助查漏；未被逐字稿或用户明确输入支持的结论，不写成决定或行动项，也不因摘要存在而自动保存一份正式来源。
- 本 Skill 不实现 ASR，不复制说话人确认、校订、页面模板或实体传播规则。
- 测试只使用 fixture/mock，不访问真实飞书、付费 API 或真实知识页面。

## 公开版状态与首次使用

状态目录 `.local/sync-feishu-recordings/` 被 Git 忽略，不能复制别人的账本。CLI 执行前核对稳定用户编号、租户和知识库目录；不一致时停止。首次日期可用 `python3 scripts/setup.py --feishu-start-from YYYY-MM-DD` 保存。入口链接可选，仅保存经验证、去除签名参数的导航信息；列表发现仍由 CLI 执行。

同时间边界重复查询并按稳定编号查重。旧待办在新窗口保留；分页尚未完成必须 `--resume`。完成状态只能由完整链验证建立，不能用队列或首次查询日期推进水位。

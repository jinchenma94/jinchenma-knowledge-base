---
name: meeting-ingestion
description: 将会议、访谈、通话或非正式交流的本地逐字稿或飞书妙记链接加工为受保护原稿、结构化会议或交流页、实体关系、时间线和行动项；开头明确声明是临时想法的录音改存为随记。用户提供会议或交流材料并要求入库时使用；用户主讲的课程或直播课使用本 Skill 的授课分支。正式写入前必须确认说话人，纳入范围的实体传播完成前不算完成。
---

# Meeting Ingestion

遵守 [公共契约](../_shared/knowledge-base-contract.md)。

## 产物

- 飞书自动纪要默认不生成正式知识库文件；已有历史快照保留。用户明确要求保存含手工补充、确认结论的飞书纪要时，才作为 `type: 收藏` 原件保存并查重。
- 完整逐字稿：`type: 逐字稿`，写入 `12-逐字稿/11-会议/YYYY/`，写入 `protected: true`，原样只读。
- 逐字稿原件的校验值（`transcript_sha256`、`transcript_bytes`、`source_kind`、`source_title`）写在正文 `## 来源校验元数据` 的 JSON 块里，放在 `## 完整逐字稿（原样）` 之前；Frontmatter 只写 Schema 登记的字段，飞书编号用 `minute_token`、`note_id`、`doc_token`。按用户要求另存纪要原件时，保留其 `source_sha256`、`source_bytes`、`revision_id` 等校验元数据。
- 结构化会议页：`type: 会议`，写入 `20-交流/11-会议/`，以 `meeting_time` 保存会议开始时间，以 `participants` 关联已确认且已建档的参会者，以 `derived_from` 关联原始材料；正文固定保留摘要、关键决策、行动项、讨论记录和原始来源，按证据需要增加少量条件章节。
- 结构化交流页：`type: 交流`，写入 `20-交流/10-交谈/`，用于朋友闲聊、饭局沟通、日常分享、偶发交谈和家庭对话等非正式互动；以 `participants` 关联已确认且已建档的参与者，以 `derived_from` 关联原始材料，正文按交流页模板保留摘要、重点内容、对用户的启示、未决问题与可能后续、转写校正清单和原始来源，证据确有需要时再增加证据限制。
- 通过建档门的实体页：按证据更新人物、组织、媒体账号和项目。会议中的个人判断需要内化时另行交给 `knowledge-analysis`。
- 临时想法录音例外：只生成一篇受保护随记，见下方“临时想法分流门”。

## 会议与交流类型门

1. 有明确议程、工作目标、决策、分工、责任人或待办的正式讨论使用 `type: 会议`。
2. 以社交、闲聊、经验交换或关系沟通为主要场景，且没有形成正式承诺和可追责分工的互动使用 `type: 交流`。
3. 不以话题是否涉及工作或商业作为唯一依据；饭局中讨论业务但未形成正式安排，仍属于“交流”。
4. 同一场互动只建立一个主页面；如中途明确转为正式会议并且原始材料可可靠分段，才允许分别建页并各自关联对应来源范围。
5. 用户作为主讲或讲师的课程、直播课、工作坊和主题授课不属于“交流”，进入下方授课分支。

## 输入路由

1. 本地逐字稿：直接沿用会议处理流程，不调用 `feishu-fetch`。
2. 飞书或 Lark `/minutes/<token>` 链接：运行双来源抓取脚本。脚本先使用 [`feishu-fetch`](../feishu-fetch/SKILL.md) 获取原生 Transcript；只有原生逐字稿明确不可用时才进入同一录音与 ASR 兜底链路。
3. 用户明确说明为会议智能纪要的飞书或 Lark `/docx/<token>` 链接：本 Skill 先按 CLI 当前版本读取 `lark-shared`、`lark-doc`、`lark-doc/references/lark-doc-fetch.md`、`lark-note` 和 `lark-vc/references/vc-domain-boundaries.md`，再运行双来源抓取脚本。脚本只读 Docx，在 `.临时` 保存固定 revision 的 Markdown 供定位录音、提取录音时间和辅助查漏，不转存为正式收藏；从文档结构中解析明确的妙记链接或 `vc-transcribe-tab`，然后把妙记链接交给 `feishu-fetch` 或按 Note 展示类型获取逐字稿。智能纪要“相关链接”同时包含妙记和普通“文字记录” Docx 时只使用妙记，不抓取文字记录；只有没有妙记时才允许按明确的 `vc-transcribe-tab` 回退 Note。
4. 其他飞书资源：报告不支持，不改用浏览器或网页抓取。

Docx 或妙记双来源抓取命令：

```bash
python3 "${agent_root}/skills/meeting-ingestion/scripts/fetch_feishu_meeting_bundle.py" \
  --vault-root "${brain_root}" \
  '<feishu-docx-or-minutes-url>'
```

脚本输出 `.临时/飞书下载/meetings/<entry_token>/meeting-bundle.json`。Docx 入口的 `entry_token` 是 `doc_token`，直接妙记入口则是 `minute_token`；直接妙记 Bundle 的 `smart_note` 为 `null`，这是正常状态。下游只读取该 Bundle，并重新校验存在的智能纪要与逐字稿相对路径、字节数和 SHA-256。Docx 中有多个妙记链接或多个 `vc-node-id` 时返回 `ambiguous_source` 并等待用户选择；两种原始记录入口都没有时返回 `raw_transcript_unavailable`。不得从文档标题、Docx token 或反链猜测 `note_id`。

### 飞书逐字稿兜底

抓取脚本始终先校验飞书原生 Transcript。API 明确失败、正文为空、Manifest/字节数/SHA-256 校验失败、飞书明确报告额度截断或逐字稿不可用，或用户明确确认有发言被遗漏时，才进入录音兜底。录音总时长与最后发言时间戳的差值仅作为核查线索，不能单独判为截断，也不能触发录音下载或 ASR；忘关录音、尾部静音及零散背景声允许没有文字。没有明确截断证据时继续使用校验通过的原生稿；内容疑点会影响主要结论时先核查或向用户确认，不用付费转录来验证猜测。明确截断的残稿不保存为候选来源，也不与外部 ASR 结果拼接。

调用方已经确认逐字稿不全时传入 `--skip-native-transcript`，脚本不再获取该原生残稿，直接进入录音兜底。只有完整性状态未知时才临时获取原生稿做上述确定性检测。

录音入口按固定优先级选择：`minute_token` 对应的 `lark-cli minutes +download --url-only` 官方签名 URL，其次是 Docx 中明确标注的录音附件 token。签名 URL 直接交给 `audio-transcription` 下载、校验并生成 Bundle，Manifest 只记录去除 query 的来源标识。两者都不存在时返回 `partial`，说明“逐字稿不可用且无可导出的录音”。上游未提供模式时脚本返回 `transcription_confirmation_required`，整批只确认一次后显式传入：

```bash
python3 "${agent_root}/skills/meeting-ingestion/scripts/fetch_feishu_meeting_bundle.py" \
  --vault-root "${brain_root}" \
  --skip-native-transcript \
  --transcription-provider aliyun \
  --transcription-mode multi \
  '<feishu-docx-or-minutes-url>'
```

录音只写入 `.临时/音频转录`，由 [`audio-transcription`](../audio-transcription/SKILL.md) 生成统一 Bundle。阿里云异步处理中保持 `staged` 并保存错误回执中的 Bundle 路径；续跑把该路径传给 `--transcription-bundle`，只查询既有 `task_id`，不重复下载录音或提交。成功后的 `meeting-bundle.json` 使用 `source_kind: external_asr`；其逐字稿按与原生 Transcript 相同的说话人确认和正式入库流程消费。

上游显式提供 `--transcription-bundle` 时，该 Bundle 优先于原生 Transcript。脚本从 Manifest 读取并校验 `provider` 与 `mode`；调用方同时传值时必须一致。已完成的 siliconflow/single 或 aliyun/multi Bundle 直接消费，未完成的阿里云 Bundle 只恢复既有任务。交接时显式传入队列保存的来源元数据：

```bash
python3 "${agent_root}/skills/meeting-ingestion/scripts/fetch_feishu_meeting_bundle.py" \
  --vault-root "${brain_root}" \
  --transcription-bundle '<bundle目录>' \
  --source-title '<飞书原始标题>' \
  --recorded-start '<yyyy-MM-ddTHH:mm:ss>' \
  --recorded-end '<yyyy-MM-ddTHH:mm:ss>' \
  --duration '<自然语言时长>' \
  --duration-ms '<毫秒>' \
  --queue-item-key 'minute:<minute_token>' \
  '<minutes-url>'
```

`minute_token`、来源 URL、原始标题、起止时间、时长和队列主键必须进入 meeting-bundle.json；缺失时不得正式发布 external_asr 原稿。

默认复用完整 Bundle。只有用户明确要求刷新时才使用 `--overwrite`，并同时传入现有 `meeting-bundle.json` 的 `--expected-bundle-sha256`；哈希不符时停止。替换通过目录级原子移动完成，旧目录保留为同级 `.bak.<hash-prefix>` 可恢复备份。

依赖关系是单向的：本 Skill 可以条件式消费 `feishu-fetch`；`feishu-fetch` 不感知、不调用本 Skill，也不创建知识页面。

## 飞书交接

所有飞书入口统一从 `meeting-bundle.json` 交接。直接妙记入口取得 `source_url`、`minute_token`、`source_title`、`note_id`、Transcript 路径、Speaker 路径和校验值；Docx 入口另有智能纪要快照、固定 revision、路径和校验值。验证所有声明文件位于对应临时目录且真实存在，重新计算所有存在正文的 SHA-256；不一致时停止处理。

将 `transcript.txt` 作为事实源。先完整阅读逐字稿并独立整理，再使用可用的飞书 AI Summary、Chapter 和 Todo 辅助查漏；差异回到逐字稿核对。`smart_note` 是可选的临时辅助材料，不是正式入库完成项；摘要不可用不阻塞已有完整逐字稿的整理。来源链接、明确的录音时间和关联编号仍保留，文档生成时间不得代替录音时间。

## 临时想法分流门

取得并校验 `meeting-bundle.json` 后、进入说话人确认门之前，每条飞书录音都先运行分流。本地逐字稿没有 Bundle，开头有同样的明确声明时改用 `capture` 保存。

```bash
python3 "${agent_root}/skills/meeting-ingestion/scripts/route_personal_thought.py" \
  --vault-root "${brain_root}" \
  --meeting-bundle '<知识库内 meeting-bundle.json 相对路径>'
```

判断只看说话人在录音开头的明确声明，不看内容像不像个人思考，也不看录音长短。开头指首段发言起 30 秒内、最多前 3 段、前 80 个字。

| 返回的 `route` | 含义 | 处理 |
|---|---|---|
| `standard` | 开头没有明确声明 | 继续原流程，不提示、不询问 |
| `personal_thought` | 有声明且全程只有一个说话人标签 | 直接发布为随记 |
| `needs_confirmation` | 有声明但出现多个说话人标签 | 不写入，只问用户这条是否按临时想法保存；否定或未答复前不分流 |

脚本只内置“接下来是我的一个临时想法”“这是我的随想”“记一下我的想法”这类固定说法。`standard` 但开头原话确实是本人在声明接下来是自己的想法时（如“随便记两句我刚想到的”），用 `--declared-phrase '<开头原话>'` 重跑；该短语必须逐字出现在开头窗口内，不得转述。开头只是提到想法、别人的想法、提问或否定时不算声明，也不得用它把录音改判。

```bash
python3 "${agent_root}/skills/meeting-ingestion/scripts/route_personal_thought.py" \
  --vault-root "${brain_root}" \
  --meeting-bundle '<知识库内 meeting-bundle.json 相对路径>' \
  --publish \
  --title '<中性短标题>' \
  --recorded-start '<录音开始时间>'
```

- 写入 `10-随记/YYYY/YYYY-MM/YYYYMMDD-HHmmss-短标题.md`，Frontmatter 固定为 `type: 随记`、`created`（录音开始时间）、`protected: true`、`source: 飞书录音`、`source_url`，脚本写后复读并运行 Frontmatter 校验。`source` 的值是同步账本识别这类页面的依据，不要改。
- 正文只保留说话原文，每段发言一段，开头声明一并保留；去掉导出头、关键词、说话人和时间戳，不加标题或模板，不润色、不总结。队列没有 `recorded_start` 时不传该参数，脚本回退到逐字稿头部的远端生成时间并以 `created_origin` 标明。
- 明确的 ASR 错误按 `capture` 同样的规则在发布前校正：读取共享词表，把校正后的完整正文写入临时文件并传 `--body-file`，回执列出校正项。发布后不再改动。
- 用户在对话中确认 `needs_confirmation`，或明确要求把某条录音存成临时想法时，加 `--user-confirmed`。
- 同源已有逐字稿时脚本报 `already_ingested` 并停止；同源已有随记时返回 `reused`，不新建。
- 发布成功后脚本自行清理本条临时产物；`external_asr` 复用外部 ASR 清理并保留 Bundle 中的完成标记。

本门命中后到此结束：不做说话人确认和人物建档，不生成逐字稿、会议页或交流页，不做实体传播和传播验证，不提取待办或观点。回执只报随记路径、命中的声明原话、校正项和清理结果。

## 强制说话人确认门

正式知识库写入前必须完成以下步骤，每场会议都暂停等待用户确认，即使所有候选均为高置信度：

1. 按“Speaker 标签＋连续时间段”切分发言；不要假设一个 Speaker 永远对应同一人物，也不要假设一个人物只对应一个 Speaker。
2. 结合自我介绍、主持人口头点名、对话称呼、文件名，以及既有人物页的文件名和 `aliases` 生成候选。
3. 向用户展示：原始标签/时间段、候选身份、别名、判断依据、置信度。
4. 等待用户逐项确认或修正。确认前只允许保留 `.临时` 下载产物，不得创建或更新正式 `逐字稿`、`会议`或实体页面。
5. 无法确认的发言保留“身份未确认”和原始标签；用户允许保持未知后，继续处理其他内容，不强行归属。
6. 用户确认后再区分飞书 `source_title` 与知识库规范标题；原始标题保留在来源元数据，规范标题用于正式页面。

## 人物建档门

说话人身份确认与人物建档分别判断，建档标准遵守 `enrich` 的实体门。初次接触、仅聊过一次且没有持续往来或实际合作证据的人，默认只记在会议或交流正文中，不逐人追加建档确认。

- 正文保留所有已确认参与者的姓名、身份介绍及发言归属；已有或本轮符合条件新建的人物页使用 Wiki 链接，其他人使用普通文字。
- `participants` 只列已确认且有实际人物页的参与者；没有符合项时不写，完整参会名单仍在正文，不为填满该字段创建人物页。
- 未建档不等于身份未知；原稿的说话人映射仍保存已确认姓名与时间范围。
- 只有通过建档门的实体进入强制传播清单。其余人员保留在会议中即可，不因缺少人物页、时间线或反链阻塞完成。后续符合建档条件时再关联这些历史会议。

## 跨会议身份补全

当本次逐字稿明确补充已入库旧会议中的 Speaker 身份时：

1. 先用会议标题、日期、议题和参与者唯一定位旧会议，不把旧会议的 Speaker 标签套到本次会议。
2. 本次发言者身份已经用户确认、其明确给出旧会议的 Speaker 与姓名映射，且没有既有冲突时，直接更新旧会议正文参与者和原始来源页的说话人映射；对应人物页及 `participants` 关系仅在通过人物建档门时更新。
3. 旧会议无法唯一定位、姓名仍有歧义或与既有记录冲突时，暂停并向用户确认；不得静默忽略。
4. 原始逐字稿正文保持不变。跨会议身份补全已经传播或明确列为待确认前，本次会议处理不得标记为 `completed`。

## 转写校订状态门

原始逐字稿始终受保护，不得因识别出错词而直接覆盖。校正采用“分析中使用规范写法、集中列清单、异议时声明式修改”的默认规则：

1. 创建会议页或交流页前读取 [本项目可选 ASR 词表](../../config/asr-vocabulary.md)。用户已确认的姓名、“已确认的常见误识别”命中且语境一致、上下文清楚表明是正确词表中的某个名称、固定专名、知识库既有页面唯一指向、大小写和通用缩写规范化，以及不改变事实语义且能够明确判断的 ASR 错误，可直接在派生分析中使用正确写法，不逐项等待用户批准；拿不准时保留原稿写法。
2. 默认不创建独立校订版逐字稿；只有用户明确要求完整校订稿时才另建版本，并以 `derived_from` 关联受保护原稿。
3. 会议页和交流页都必须集中列出完整校正清单，至少包含原稿写法、分析采用写法和判断依据，并明确说明原稿未修改；本次没有确定性校正时也用一句话说明，不生成空表格。
4. 无法可靠还原、存在两个以上合理候选，或会改变人物身份、数字、事实、因果、情绪和不确定性的内容不得猜测；保持原样，并列入“未自动校正”。这些项目默认不阻塞其余处理。
5. 只有缺失内容会实质改变页面归属、参与者身份、敏感事实或主要结论时，才暂停并明确标记`需要用户确认`；普通未识别词不要求用户先确认。
6. 用户对某项校正提出异议后，按用户最新声明修改分析页中的对应表达和校正清单；受保护原稿保持不变。
7. 完成回执必须说明校正清单所在页面、原稿是否保持不变，以及仍未自动校正的项目。

## 交流页完整性门

交流页不能只复述飞书摘要。写入前先完整读取逐字稿并按时间顺序建立临时主题清单；有可用飞书智能章节时再辅助查漏，没有时直接按逐字稿完成。临时清单不写进正式页面。

必须保留能体现参与者核心立场或方法的观点、对用户当前产品或判断有影响的信息、重要理由与反例、实质分歧、能解释参与者能力和关系背景的经历，以及具体工作流、技术路线、风险和未决问题。只省略环境闲聊、机械重复、无意义插话、无法形成信息的残句和不影响理解的细枝末节。

不按固定字数或小节数量裁剪。摘要保持 5～8 条，完整信息放入按实际议题组织的“重点内容”；重要观点注明说话人和逐字稿时间范围。个性化分析单列“对你的启示”，同时引用对话证据与相关个人上下文或知识页面，明确区分原话、共同判断和 Agent 推断。

创建或重构交流页前，完整读取并遵守[交流页模板](references/exchange-page-template.md)。

## 处理流程

1. 完成输入路由与来源校验，先过“临时想法分流门”；命中则按该门结束，其余录音继续以下步骤。
2. 根据“会议与交流类型门”确认页面类型、时间、原稿完整度和用户允许的处理范围，再完成强制说话人确认门。
3. 保存或复用完整逐字稿，正文不得改写。Docx 入口的自动纪要仅作临时辅助材料，不默认创建正式快照；已有历史快照不删除、不改写。飞书兜底录音和 ASR 中间产物只保留在 `.临时`。
4. external_asr 在说话人确认后运行 `publish_external_asr_transcript.py`。脚本校验 Meeting Bundle、Transcript、Segments 和完整 Speaker 映射后创建原稿，正文哈希写入来源校验元数据，后续清理只比较正文哈希。
5. 解析参会者和被实质讨论的实体；用文件名、`aliases` 和明确身份信息查重，再按人物建档门及 `enrich` 实体门确定本次传播范围。
6. 身份已确认且有实际人物页时写入 `participants` 并建立正文 Wiki 内链；未建档者以普通文字保留在正文名单和发言归属中，只有身份未知者写入未解析项。`participants` 仅用于会议、访谈、通话、工作坊和交流等一次性参与场景，不用于项目成员或负责人。
7. 基于完整逐字稿创建一份结构化页面：正式会议按会议页模板创建；非正式交流按交流页模板创建 `type: 交流` 的页面，不伪造关键决策或行动项。独立整理后可用智能纪要查漏；无法在逐字稿核实的内容不进入事实、决策或行动项，确实影响理解时才作为待确认问题并附飞书链接。`derived_from` 关联正式逐字稿及实际保存的其他直接来源，不链接已清理的临时快照，也不生成不存在的智能纪要 Wiki 链接。原始来源保留可用的飞书外链；其他相关页面写正文 Wiki 链接，不另设关系字段。
8. 仅对纳入本次传播范围的实体使用 `enrich`：将带会议回链的事件按实际发生时间插入实体时间线的正确倒序位置，不能按素材到达或入库顺序机械追加到顶部或底部；同日排序和时间精度按 `enrich` 的统一规则处理。必要时维护开放事项和当前关系。只有新证据实质改变实体身份、稳定角色、对用户的重要性、用户连接、关系当前状态，或公司/组织的定位与当前合作状态时，才按 `enrich` 的概要契约整体重写开头概要；不得用“本次会议中的角色或发言摘要”替换实体概要。
9. 会议中的判断不在本流程自动生成观点或主题；用户要求内化时，将完整会议页交给 `knowledge-analysis`。
10. 写后验证会议页到实体的链接，以及实体页时间线或开放事项到会议页的回链。

## 传播矩阵与完成门

为本次会议单独维护执行回执；实体矩阵只列通过建档门的对象，允许 `entities: []`。正文保留但未建档的人不填成缺失实体或失败项。覆盖：

| 对象 | 页面 | 关系 | 时间线 | 决定 | 行动项 | 出链 | 回链 | 状态 |
|---|---|---|---|---|---|---|---|---|
| 会议页 | `<path>` | pass/fail | n-a | pass/fail | pass/fail | pass/fail | n-a | completed/partial |
| 人物/公司/组织/媒体账号/项目 | `<path>` | pass/fail/n-a | pass/fail/n-a | pass/fail/n-a | pass/fail/n-a | n-a | pass/fail | completed/partial |

决定传播到相关项目或实体的当前状态/时间线；行动项传播到明确 owner 的开放事项或任务承载页。负责人已确认但未建档、且没有适合的既有项目或任务承载页时，行动项保留在会议页并写明姓名；回执以会议页作为 `owner_page`、对应行动项作为证据，不为满足校验新建人物页。无法确认 owner 时保留在会议页并记为未解析，不伪造归属。

创建回执 JSON 后运行：

```bash
python3 "${agent_root}/skills/meeting-ingestion/scripts/validate_propagation.py" \
  --vault-root "${brain_root}" \
  --receipt '<知识库内临时回执相对路径>'
```

验证器检查受保护来源 SHA-256、`Summary`、`Key Decisions`、`Action Items`、`Discussion Notes`、实体页存在、关系证据、时间线证据、反链，以及决定和行动项在目标页中的逐字证据。回执中的实体项必须提供 `relationship_evidence`、`timeline_evidence`，决定和行动项必须提供目标页可定位的 `evidence`；验证器不接受只有 `propagated: true` 的自我声明。任一必需项失败时本 Skill 返回 `partial`，不得把“会议页已创建”报告为完成。

## 正式会议页模板

创建或重构正式会议页前，完整读取并遵守 [会议页模板](references/meeting-page-template.md)。模板固定 `Summary`、`Key Decisions`、`Action Items` 和 `Discussion Notes` 核心结构，以原始来源链接替代正文内嵌逐字稿。

## 非正式交流页模板

创建或重构 `type: 交流` 的页面前，完整读取并遵守[交流页模板](references/exchange-page-template.md)。模板只固定六个核心部分；议题数量由原稿决定，不为形式完整增加空章节。

## 边界

- 不自动生成个人观点或主题。
- 不为顺带提及的普通词语或低价值实体建空壳页。
- 不改写逐字稿，不静默补全无法确认的参会者。
- 正式入库后的受保护原稿是逐字稿的唯一长期副本。无论来源是飞书原生 Transcript 还是 `external_asr`，正式原稿、派生页和传播全部验证后都必须删除该项目的下载逐字稿、飞书自动纪要临时快照、录音、转码切片、临时分析文件及内容型 Bundle；失败或未完成时才保留恢复材料。`external_asr` 使用 `cleanup_external_asr_recording.py` 删除浏览器暂存录音及整个 ASR 临时 Bundle，包括 Manifest、临时逐字稿、Segments 和 Provider 响应；清理失败时保持 `partial`，不得标记完成。
- 不在 Agent 仓库或知识库非规范目录另存逐字稿副本。项目完成后清理散落的下载文件、临时主题清单和其他内容型中间产物；同步水位、队列完成校验和正式来源元数据不属于内容副本，可以保留。
- 每个事实、决策和行动项都应能回到原稿位置或明确用户输入。
- 会议页 Frontmatter 必须写 `meeting_time`，只记录会议开始时间，格式为带秒的本地时间 `yyyy-MM-ddTHH:mm:ss`；结束时间和时长放正文或原始来源元数据。
- 会议时间以明确的录音时间或会议实际发生时间为准；文档创建、纪要生成、页面更新和 revision 时间只属于来源元数据，不得代替会议时间。
- 会议页和交流页必须写 `derived_from`；`participants` 只列已建档的参与者，没有就不写，未解析身份记在正文。两者都是 Wiki 链接列表，不用普通字符串伪造人物关系。
- 关系只在会议页规范一侧写一次；人物页不重复写 `participated_in`，原始来源页不重复写 `derives`，反向查询使用 Obsidian 反链。
- Frontmatter 按契约和 Schema 写。
- 新文件名不得包含空格；使用日期前缀时采用 `YYYYMMDD-标题.md`。自然文本标题写正文一级标题。
- 智能纪要与会议逐字稿写入前按来源 URL、Docx token、Minute token 和正文哈希查重，不覆盖或静默合并已有唯一原件。
- 正式会议页以模板核心结构为固定骨架，只按模板声明的触发条件增加当前现状、未决问题或证据限制；不得把实体传播矩阵、抓取过程或校验日志写进正文。
- 交流页不得用栏目数量制造分析深度；不把临时主题清单、抓取过程、传播矩阵或校验日志写进正文，也不得为追求简短而合并掉会改变理解的重要观点。

输出统一回执、会议页、原稿页、分析页中的校正清单、未自动校正项、完整传播矩阵、未解析项、临时下载路径和验证结果。

端到端测试只使用临时知识库和飞书 mock，覆盖原始 Bundle → 会议页 → 实体/关系/时间线/决定/行动项传播以及必需传播失败时的 `partial`；测试不得访问真实飞书或真实知识页面。

## 授课分支（统一入口）

用户作为主讲、讲师或主要分享者，活动以结构化知识、方法或练习为目标时，使用 `type: 授课`。正式原稿放 `12-逐字稿/12-授课/YYYY/`，整理页放 `20-交流/12-授课/`。形式（直播、录播、线下或混合）写在正文，不影响类型。

1. 复用本 Skill 的来源获取、完整性校验和说话人确认；不要重复下载已校验的 Bundle。
2. 完整读取[授课页模板](references/teaching-event-page-template.md)，保留活动信息、课程摘要、教学设计与现场反馈、教学内容记录、课后事项、证据限制、校正清单与来源。无明确决策时不创建会议式的关键决策。
3. 先保存受保护逐字稿，再从落盘原稿生成授课页。用户的实际发言与教学意图、学员反馈和 Agent 分析分开写。未知静默观众不推测、不建档。
4. 参与者只关联已确认且有实际人物页的对象；其他已确认姓名保留正文。实体候选使用 entity-propagation，经确认后由 enrich 写入。
5. 使用同一 `validate_propagation.py`，回执 `page_kind: teaching`、`meeting_page` 指向授课页；无决策时 `decisions: []`，无明确课后事项时 `action_items: []`，不制造内容满足校验。
6. 历史飞书来源元数据补齐使用本目录 `scripts/link_feishu_teaching_source.py`。明确授权才可传 `--allow-protected-metadata`；不改原稿正文、不覆盖已有来源。
7. 使用统一完成门，完成后清理内容型临时文件；失败保留恢复材料。外部他人发布的课程仍由 media-ingest 摄入，不属于用户主讲的授课事件。

# Skill 路由

所有操作遵守[公共契约](_shared/knowledge-base-contract.md)。

| 请求 | Skill |
|---|---|
| 记想法、日记、个人文字 | [capture](capture/SKILL.md) |
| 查资料、找来源、找创作素材 | [query](query/SKILL.md) |
| 收藏外部文章、书籍、视频、播客等 | [media-ingest](media-ingest/SKILL.md) |
| 保存完整 AI 对话 | [ai-dialogue-ingest](ai-dialogue-ingest/SKILL.md) |
| 分析完整材料、确认后内化观点 | [knowledge-analysis](knowledge-analysis/SKILL.md) |
| 从原始记录提取信息更新候选 | [entity-propagation](entity-propagation/SKILL.md) |
| 写入已确认的人物、组织、账号、项目及个人信息 | [enrich](enrich/SKILL.md) |
| 同步飞书录音、录音豆、智能纪要与妙记列表 | [sync-feishu-recordings](sync-feishu-recordings/SKILL.md) |
| 只下载单条妙记 | [feishu-fetch](feishu-fetch/SKILL.md) |
| 音视频转写 | [audio-transcription](audio-transcription/SKILL.md) |
| 会议、交流、用户主讲课程或分享入库 | [meeting-ingestion](meeting-ingestion/SKILL.md) |

录音同步 → 统一入库入口 → 会议／交流／授课分支。获取层调用 feishu-fetch；仅需兜底时调用 audio-transcription。实体候选经确认后交给 enrich。首次配置通过项目入口和 setup 脚本处理，不另设 Skill。

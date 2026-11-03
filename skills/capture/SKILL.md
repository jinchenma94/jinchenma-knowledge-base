---
name: capture
description: 保存一条个人想法或日记文字，只纠正明确的 ASR 错误，其余原文完整保留。用于“记录一下”“记个想法”“记日记”等纯文字记录，不处理带音频原件或外部材料的输入。
---

# Capture

遵守 [公共契约](../_shared/knowledge-base-contract.md)。一次输入保存一页，不执行全库查重，不覆盖旧记录。

## 原文与类型

- 默认保存为 `type: 随记`；只有明确要求“记日记”或“保存为日记”时使用 `type: 日记`。
- 读取 [共享 ASR 词表](../../config/asr-vocabulary.md)，只纠正语境明确的误识别，拿不准就保留。用户明确要求原样保存或“一个字别改”时跳过纠正。
- 除明确的 ASR 修正外，保留所有语气词、重复、标点、空行及句序；不润色、重排、总结或补结尾。正文不加标题或模板。
- 分析、提炼不属于本 Skill；带音频原件先用 `audio-transcription` 转写，外部材料使用 `media-ingest`。

## 保存

将最终正文写入临时文件，调用保存脚本：

```bash
python3 "${agent_root}/skills/capture/scripts/save_capture.py" \
  --vault-root "${brain_root}" \
  --body-file '<最终正文临时文件>' \
  --type '<随记或日记>' \
  --title '<中性短标题>' \
  --created '<YYYY-MM-DDTHH:mm:ss>'
```

- 元数据写 `type`、`created`、`protected: true`，日记另加 `date`；标题只进文件名。脚本读取本 Agent 的 Schema。
- 随记写入 `10-随记/YYYY/YYYY-MM/`；日记写入 `11-日记/YYYY/`，遵守 [日记日界线](../_shared/references/diary-day-boundary.md)，用 `--record-date '<YYYY-MM-DD>'` 传入归属日期。目录以 Schema 的 `paths` 为准。
- 文件名为 `YYYYMMDD-HHmmss-短标题.md`，同名追加数字；日记日期取归属日期。每次输入新建，即使正文相同也不复用。
- 脚本新建页面后复读比对正文；不运行 Git。返回 `write_verified: true` 和 `path` 才允许按授权继续备份，失败时说明问题。
- 标签、图片附件、纠正旧记录仅在需要时读取 [可选输入](references/optional-inputs.md)；现有可选脚本参数保持可用。

## 备份与回复

保存验证成功后，仅在用户明确要求时按 [可选 Git 备份](references/backup.md) 备份本轮精确路径；用户明确要求不提交或不推送时遵从。脚本完成只代表保存成功，最终状态还需考虑备份结果。

正常只回复“已保存”及文件链接；发生 ASR 修正时简短列出。有失败时说明已保存什么、差什么。

不自动生成 Tags、关系、事项、观点或分析。

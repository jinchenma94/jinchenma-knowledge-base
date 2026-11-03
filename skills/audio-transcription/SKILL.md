---
name: audio-transcription
description: 将本地音频、视频或 HTTPS 媒体确定性转写为统一、可校验的 Transcript Bundle；单人口播使用硅基流动 SenseVoice，多人会议、访谈或播客使用阿里云 Paraformer Speaker Diarization。用户要求语音转文字、视频逐字稿、多人说话人分离，或其他 Skill 需要独立 ASR 能力时使用；Provider 或单人/多人未明确时先集中确认，不负责下载业务来源或知识库入库。
---

# Audio Transcription

遵守[公共契约](../_shared/knowledge-base-contract.md)。本 Skill 只负责把明确输入转换为统一 Bundle；来源获取、正式页面、说话人身份确认和实体传播由调用方负责。

## 选择门

1. 调用方已明确 `provider` 与 `mode` 时直接执行，不重复询问。
2. 单人口播使用 `provider=siliconflow mode=single`；多人会议、访谈、通话或播客使用 `provider=aliyun mode=multi`。
3. 信息不足时按整批只确认一次。不得根据声音自动猜测、不得静默切换 Provider。
4. 底层脚本不交互；首次提交必须显式传入 `--provider` 和 `--mode`。

## 执行

先确认 `${brain_root}`，再运行：

```bash
python3 "${agent_root}/skills/audio-transcription/scripts/transcribe_audio.py" \
  --input '<local-path-or-https-url>' \
  --provider siliconflow|aliyun \
  --mode single|multi \
  --output-root "${brain_root}/.临时/音频转录" \
  [--speaker-count N]
```

中断的阿里云异步任务使用首次回执中的 Bundle 路径恢复：

```bash
python3 "${agent_root}/skills/audio-transcription/scripts/transcribe_audio.py" \
  --resume '<bundle-path>'
```

脚本只从 `${agent_root}/config/credentials.local.json` 读取 Key，并要求权限为 `600`。阿里云协议与限制见 [Aliyun Paraformer](references/aliyun-paraformer.md)，硅基流动协议见 [SiliconFlow SenseVoice](references/siliconflow-sensevoice.md)。

`--resume` 也可重新校验并返回任一 Provider 的已完成 Bundle；只有未完成任务的网络恢复仍限于阿里云。调用方显式传入已完成 Bundle 时不得重复提交。

## Bundle 契约

成功目录固定包含 `manifest.json`、`transcript.txt`、`segments.json` 和 `provider-response.json`。下游只信任 `manifest.json` 中声明的相对路径、字节数和 SHA-256，并重新计算校验值。

- `single`：`transcript.txt` 保存连续正文；Segments 的 `speaker_id`、起止时间为空。
- `multi`：每段使用 `Speaker <chunk>/<speaker> HH:MM:SS.mmm` 标题；不同 Chunk 的同号 Speaker 不视为同一人。
- 阿里云处理中状态为 `submitted`；只允许使用 `--resume` 续跑，不重复创建任务。
- Provider 响应为空、子任务失败、哈希不一致或正文为空时返回失败，不生成伪造 Transcript。

## 清理边界

- 脚本保留原始下载、转码切片和 Bundle，不自行删除上游来源。
- 调用方只有在正式逐字稿写入、复读且哈希一致，并完成下游结构化页面与传播验证后，才可删除 Manifest 中 `cleanup_allowed: true` 的上游临时录音、Bundle `work/` 原始副本和转码切片。
- 失败、中断或正式写入未验证时必须保留临时文件用于恢复。

## 完成门

- 四个固定文件存在且可解析；Transcript 非空。
- Manifest 的正文与 Segments 哈希、字节数与磁盘一致。
- 多人模式每个 Segment 都有命名空间化 Speaker、毫秒时间范围和非空正文。
- 回执报告 Provider、模型、模式、时长、分段数、Speaker 数、Bundle 路径与恢复入口。

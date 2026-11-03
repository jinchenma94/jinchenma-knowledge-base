# SiliconFlow SenseVoice

## 固定配置

- 接口：`POST https://api.siliconflow.cn/v1/audio/transcriptions`
- 模型：`FunAudioLLM/SenseVoiceSmall`
- 上传字段：`file`、`model`
- 成功必须返回非空字符串 `text`。

## 音频门

先转换为 16 kHz mono MP3。单片上限固定为 50 MiB；超过时按时长切成多个小片，逐片调用并按顺序合并。SenseVoice 当前路径不提供可靠的多人 Speaker Diarization，因此统一结果中的 Speaker 与时间字段为空。

Provider 失败时直接返回失败，不自动切换阿里云。

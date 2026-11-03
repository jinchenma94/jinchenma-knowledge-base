# Aliyun Paraformer

## 固定配置

- 模型：`paraformer-v2`
- 提交：`POST https://dashscope.aliyuncs.com/api/v1/services/audio/asr/transcription`
- 查询：`GET https://dashscope.aliyuncs.com/api/v1/tasks/{task_id}`
- 参数：`diarization_enabled=true`、`language_hints=["zh","en"]`
- 设置 `special_word_filter={"system_reserved_filter":false}`，避免系统默认遮蔽原稿。
- `speaker_count` 只作为 2–100 的参考值，不保证严格输出该人数。

## 本地文件

先通过 `GET https://dashscope.aliyuncs.com/api/v1/uploads?action=getPolicy&model=paraformer-v2` 获取上传策略，再向返回的 OSS Host 以 multipart 表单上传。生成 `oss://<key>`，提交 ASR 时增加 `X-DashScope-OssResourceResolve: enable`。

临时 OSS URL 有效 48 小时；`transcription_url` 有效 24 小时。任务成功后立即下载原始 JSON 到 Bundle。

## 音频门

- Speaker Diarization 只处理单声道；提交前使用 `ffprobe` 验证并由 `ffmpeg` 转成 16 kHz mono MP3。
- 单段固定不超过 6,600 秒。更长媒体按时间切片，并把 Speaker 标识命名为空间 `chunk-NN/speaker-X`。
- 总任务 `SUCCEEDED` 不代表每个子任务成功；必须检查 `subtask_status`。

官方参考：

- https://help.aliyun.com/zh/model-studio/paraformer-recorded-speech-recognition-restful-api
- https://help.aliyun.com/zh/model-studio/get-temporary-file-url

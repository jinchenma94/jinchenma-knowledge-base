# 配置与接口

`config/locations.local.json` 为本机设置，显式路径参数优先。使用 `scripts/setup.py` 创建或更新；不要复制其他人的配置。示例配置不会被当作运行配置。所有运行数据被 Git 忽略。

| 字段 | 用途 |
|---|---|
| brain_root | 本项目外部的绝对知识库路径 |
| timezone | IANA 时区；初始化时明确确认 |
| diary_day_start_hour | 日记跨日分界，默认 6；0 为自然日 |
| feishu.start_from | 首次查询起点；不等于已完成同步水位 |
| feishu.entries | 可选已验证入口 URL 及其类型；不替代授权 |
| media.cookies_from_browser | 使用者明确选择的浏览器来源 |
| images.mode / picgo_url | local（默认）或明确配置后的 picgo |

`setup.py --mode create` 只创建空目录骨架。`--mode attach` 仅保存设置，不迁移、校验或修复已有库；业务执行时按当前 Schema 检查具体文件。无参数调用复用配置，不覆盖内容。

基础脚本使用标准库；飞书的完整 Frontmatter/模板处理需 PyYAML，ASR 需 requests。大媒体和临时内容留在实际知识库内，不放底座仓库。

每个 CLI 可使用 `--help`。多数业务脚本保留显式 `--vault-root`，Agent 先解析配置再传入。capture、对话入库和同步入口支持本机配置回退。校验默认只读，`--new-page` 检查路径，`--check-write` 检查原件写入门。

同步状态位于 `.local/sync-feishu-recordings/`，含账号／目录绑定、独立 bootstrap 起点、queue 和 ledger。bootstrap 是用户选择的查询下界；账本记录只在完整链验证后创建。原有待办不会因开始下一轮发现被删除。更换账号或目录应使用独立项目副本，或在确认旧状态归属后显式迁移，不能仅改绑定文件绕过检查。

飞书入口只接受 HTTPS 飞书／Lark 地址；配置不存 query 或 fragment，以免留下签名或授权参数。具体列表页面的可识别范围受当前客户端和 CLI 支持限制，无法识别时可以不保存 URL，改用账号发现。CLI 返回稳定用户编号才允许绑定状态，显示名不足以区分身份。

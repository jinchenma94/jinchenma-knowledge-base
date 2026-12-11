# Jinchenma Knowledge Base

供 AI Agent 使用的个人知识库底座：内容类型目录、原件保护、来源追溯，以及 11 个记录、查询、采集、分析和信息维护 Skill。支持飞书录音同步；会议、交流与授课使用统一入库入口。

底座和真实知识库分开放置。此项目不包含个人笔记、账号、录音或凭证。GitHub 仓库：[jinchenma-knowledge-base](https://github.com/jinchenma94/jinchenma-knowledge-base)。采用 [CC BY-NC 4.0](LICENSE)，仅限非商业用途；公开分享或发布二创时须署名、标注来源并说明修改。

## 快速开始

基础脚本需要 Python 3.10+。先把本项目作为 Agent 工作目录，读取 [AGENTS.md](AGENTS.md)，让 Agent 按需调用 [Skill 路由](skills/RESOLVER.md)。不需要复制到全局 Skills 目录。

对 Agent 说：

> 请读取这个项目的 AGENTS.md，帮我把知识库建立在我指定的独立目录中，先确认目录、时区和日记日界线。

也可以在终端运行（将示例路径替换为自己的绝对路径）：

```bash
python3 scripts/setup.py --vault-root /absolute/path/to/your-vault --mode create --timezone Asia/Shanghai --day-start-hour 6
```

已有知识库将 `create` 改为 `attach`；不会迁移或改写已有文件。重复运行不带参数的 setup 会复用有效配置。知识库目录不能位于本项目内，也不能包含本项目。

```bash
python3 scripts/setup.py
python3 scripts/resolve-location.py brain_root
```

## 用法

- “记一下这个想法：……” → capture，保存原文。
- “查找关于这个问题的材料，告诉我来源和证据缺口” → query。
- “收藏这篇文章，只保存原文” → media-ingest。
- “保存这份完整 AI 对话，并整理笔记” → ai-dialogue-ingest。
- “分析这几份完整材料，先展示候选观点” → knowledge-analysis，经确认后内化。
- “同步飞书录音，先看新记录和说话人” → sync-feishu-recordings。

完整对话归档的脚本接收特定来源 JSON；详情见 [对话 Skill](skills/ai-dialogue-ingest/SKILL.md) 和虚构测试。当前没有通用聊天导出转换器。自动读取对话需要客户端支持相应工具，缺少时不能用摘要代替原稿。

## 飞书首次使用

安装 lark-cli 及与当前 CLI 匹配的官方 Skill 文档，按官方安装文档登录并授予必要只读权限。项目不保存 CLI 的登录凭证，也不写回飞书。

```bash
python3 -m pip install -r requirements-feishu.txt
python3 scripts/setup.py --check feishu
python3 scripts/setup.py --feishu-start-from 2026-01-01
python3 skills/sync-feishu-recordings/scripts/discover_feishu_records.py
```

起始日期由使用者选择。空库可从该日期开始，首次起点不代表已经同步；已有库也可验证完整本地来源链后初始化账本。未分页完用同一命令加 `--resume`。脚本负责发现和队列，Agent 完成说话人确认、正式入库、关联校验和清理后再标记完成。

个人列表 URL 为可选导航入口，可用 `setup.py --feishu-entry <URL>` 配置；真实搜索由 CLI 身份决定。单条妙记或智能纪要链接直接交给统一入库 Skill。不能把导航链接当作访问授权。

账号或知识库与既有同步状态不一致时会停止。状态在 `.local/`，属于使用者私人运行数据，不提交、不共享。

## 可选能力

| 能力 | 额外要求 |
|---|---|
| 飞书 | lark-cli、官方配套文档、PyYAML、使用者自己的授权 |
| ASR | requirements-asr.txt、FFmpeg/ffprobe、使用者自己的服务凭证与明确 Provider/模式 |
| 公众号 | 支持 `weixin download` 的 OpenCLI 及对应环境 |
| 抖音 | uv、yt-dlp、FFmpeg/ffprobe、明确选择的浏览器登录态，以及 ASR 配置 |
| 图片 | 默认本地；可选 PicGo，需明确提供服务地址；剪贴板与 HEIC 转换依赖本机工具 |
| PDF、办公文档等 | 客户端可用的对应完整提取工具，缺少时说明，不承诺已具备 |

按需运行 `python3 scripts/setup.py --check feishu|asr|weixin|douyin|images`（选择一个功能名）。这只检查本机工具，不证明远端权限或额度可用。

ASR 密钥由使用者在终端把 `config/credentials.example.json` 复制为 `config/credentials.local.json`，自行填入并执行 `chmod 600 config/credentials.local.json`。不要贴到聊天或命令参数中。原生逐字稿完整时不会提交 ASR；需要转写时先明确模式和服务，可能发生服务费用。

浏览器用 `setup.py --browser <browser>` 配置。图床用 `setup.py --image-mode picgo --picgo-url <service-url>` 启用，恢复本地用 `--image-mode local`。

## 规则、示例与验证

- [公共契约](skills/_shared/knowledge-base-contract.md)：分类、原件保护、来源链、写入与维护。
- [Schema](config/knowledge-base/知识库Schema.json)：页面类型、路径与字段。
- [配置说明](docs/configuration.md)：首次设置、可选服务与路径。
- [虚构来源链](examples/README.md)：原始材料 → 分析 → 确认后的观点。
- [迁移说明](docs/migration.md)：公开版必要差异、验证范围及真实验收限制。
- [验证记录](docs/verification.md)：测试结果与尚未进行的真实环境验收。

```bash
python3 -m pip install -r requirements-dev.txt
python3 scripts/run_tests.py
python3 scripts/check_project.py
```

校验脚本支持本项目使用的扁平 Frontmatter 子集；不是完整 YAML/JSON Schema 实现，也不是操作系统写保护。Agent 仍须执行写前检查、来源核对和授权边界。Git 与外部备份由使用者按需配置；本项目不自动提交、推送或发布。

## 许可与署名

Copyright © 2026 金尘马（Jinchenma）。

除另行标注的第三方内容外，本仓库中的规则、Skill、脚本、模板、示例和文档统一采用 **Creative Commons 署名—非商业性使用 4.0 国际许可协议（CC BY-NC 4.0）**。许可全文见 [LICENSE](LICENSE)，署名信息见 [NOTICE](NOTICE)，中文概要见 [CC 官方说明](https://creativecommons.org/licenses/by-nc/4.0/deed.zh-hans)。

- 允许在非商业用途下学习、使用、复制、修改和分享。
- 未经权利人另行授权，禁止将本项目或其改编作品用于商业用途。非商业性的具体含义以许可全文为准。
- 公开分享本项目或发布二次创作时，须署名“金尘马（Jinchenma）”，保留版权及许可声明，提供原项目和许可证链接，并注明是否修改；已有修改说明也应保留。
- 署名不得暗示原作者为二创版本或其使用方式背书。个人修改无需强制公开。

署名示例（按实际修改情况填写）：

> 本项目基于[金尘马（Jinchenma）的 jinchenma-knowledge-base](https://github.com/jinchenma94/jinchenma-knowledge-base) 修改。
> 原项目采用 [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/)；本版本修改了……，仅供非商业用途。

上述说明是许可概要，完整权利、条件、例外和限制以 LICENSE 为准。外部依赖适用其各自许可证；使用者自行保存的知识内容不因使用本底座而自动采用本许可。本项目属于源码公开、非商业许可项目。

## 关于作者

我是金尘马，AI 内容创作者、企业 AI 实战讲师，也是[尘AI派](https://chenaipai.com)社群的主理人。

- X：[@jinchenma_ai](https://x.com/jinchenma_ai)
- 抖音：[金尘马](https://v.douyin.com/n51hDk8pmGs)（抖音号 78151715599）
- 小红书：[金尘马](https://xhslink.com/m/8KZ5NO7DW29)（小红书号 5908880646）
- B 站：[金尘马](https://space.bilibili.com/3690985529805565)
- 微信公众号、微信视频号：在微信对应入口搜索「金尘马」。

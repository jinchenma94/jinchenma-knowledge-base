# 微信公众号链接路由

适用于 `https://mp.weixin.qq.com/s/...` 和 `https://mp.weixin.qq.com/s?...` 文章链接。

## 获取

使用 `opencli weixin download` 获取 Markdown，先写入一次性暂存目录：

```bash
staging_dir="$(mktemp -d -t media-ingest-weixin)"
trap 'rm -rf "$staging_dir"' EXIT
opencli weixin download \
  --url '<article-url>' \
  --output "$staging_dir" \
  --window background \
  --site-session ephemeral \
  --keep-tab false \
  -f yaml
```

仅在 `status: success` 且 `saved` 指向完整 Markdown 时落库；默认保留图片，并记录 URL、标题、公众号名称、发布时间、保存路径、正文范围和 SHA-256。获取失败或正文不完整时，按主 Skill 报告 `partial/failed`，不把摘要或页面片段称为完整正文。

## 落库

微信公众号文章是 `收藏`，写入 `14-收藏/10-文章与网页/YYYY/`。

公众号名称取文章顶部或页面底部的公众号资料，写入 `author`。

```yaml
---
type: 收藏
title: 示例文章
created: 2026-08-06T22:26:05
tags:
  - "#AI/企业落地"
source_platform: 微信公众号
author: 示例公众号
source_url: https://mp.weixin.qq.com/s/EXAMPLE_ARTICLE_ID
published_at: 2026-08-04T21:32:00
---
```

正文按 OpenCLI Markdown 保存，保留原文内容和末尾信息，不做二次改写；确定属于工具包装的重复标题、来源链接和发布时间行移入 Frontmatter。页面已有的其他合法 Frontmatter 字段保持不变。公众号名称不是文章作者，不因抓到公众号名称自动创建作者实体。

用户只要求收藏时到此为止；要求分析时另写知识页，不在收藏页内混入摘要或判断。

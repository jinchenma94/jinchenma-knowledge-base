# 媒体账号页模板

## 用途

- 用于所有 `type: 媒体账号` 页面的创建、补全与重构。
- 一个平台账号单独一页；同一创作者的跨平台账号、背后的人或公司用正文 Wiki 链接表达。

## Frontmatter

```yaml
---
type: 媒体账号
created: yyyy-MM-ddTHH:mm:ss
platforms:
  - "B站"
source_url: https://example.com/account
aliases:
  - "账号名称"
---
```

- `platforms` 取 Schema 登记的平台名；`source_url` 必须是可确认的 HTTP(S) 平台主页，不得使用单条内容 URL；账号名称写 `aliases`。
- 文件名使用 `账号名称-平台.md`；文件名中的空白按公共契约折叠为连字符。
- `derived_from` 只在确有值时添加。不保存粉丝数、活跃状态、Handle 或账号角色。

## 正文

```markdown
# 账号名称｜平台

> 这是哪个平台的什么账号，以及为什么值得持续记录。（来源：……）

## 账号观察

只记录有证据的内容定位、表达特点、稳定栏目或对标观察。

---

## 时间线

- YYYY-MM-DD｜足以改变对账号理解的事件。（来源：……）
```

没有账号观察或时间线时不创建空章节。已入库内容由收藏页 `author` 反链聚合，不在账号页维护重复内容列表。

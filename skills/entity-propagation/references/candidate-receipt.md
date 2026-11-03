# 实体传导候选回执

回执是候选分析、用户确认和写后验证之间的机器接口。它暂存在知识库 `.临时/entity-propagation/<run-id>/receipt.json`，不是知识页面。

## 顶层结构

```json
{
  "schema_version": 1,
  "status": "awaiting_confirmation",
  "sources": [
    {
      "path": "10-随记/示例.md",
      "type": "随记",
      "sha256": "<64 位小写十六进制>"
    }
  ],
  "approved_candidate_ids": [],
  "candidates": []
}
```

`status` 只使用 `awaiting_confirmation`、`approved`、`partial`、`completed`。候选阶段批准列表必须为空；写入阶段只处理 `approved_candidate_ids` 中的候选。

## 候选结构

```json
{
  "candidate_id": "ep-001",
  "entity_type": "人物",
  "resolution": {
    "status": "matched",
    "target_path": "60-人物关系/10-人物/示例人物.md"
  },
  "action": "update",
  "target_sha256_before": "<候选分析时目标页的 SHA-256；新建目标为 null>",
  "claim_kind": "role",
  "claim": "示例人物目前负责示例项目。",
  "temporal_scope": "current",
  "proposed_section": "当前认知",
  "relationship": null,
  "source": {
    "path": "10-随记/示例.md",
    "sha256": "<与 sources 一致>",
    "locator": "正文第 3 段",
    "excerpt": "<来源中连续存在的逐字证据>"
  },
  "confidence": "high",
  "significance": "未来项目查询需要知道负责人",
  "conflict": {
    "status": "none",
    "detail": null
  },
  "contains_sensitive": false,
  "written_evidence": null
}
```

- `resolution.status`：`matched`、`new`、`ambiguous`、`blocked`。
- `action`：`create`、`update`、`skip`。
- `target_sha256_before`：更新候选必须记录候选分析时目标页哈希；新建候选必须为 `null`。它既防止写入前目标被并发修改，也用于证明未批准目标没有变化。
- `temporal_scope`：`current`、`historical`、`unknown`。`unknown` 不得直接传播为稳定事实。
- `confidence`：`high`、`medium`、`low`。低置信度可展示但不建议批准。
- `conflict.status`：`none`、`recorded`、`unresolved`。未解决冲突必须保留双方来源。
- `written_evidence` 在写入前为 `null`；写入后填写目标页中连续存在的实际文本，不填写计划文本或摘要。

个人类型的目标固定为：`个人档案 → 99-配置/10-个人资料/个人档案.md`、`个人状态 → 99-配置/10-个人资料/当前状态.md`、`个人偏好 → 99-配置/10-个人资料/价值观与偏好.md`（三页的 `type` 都是 `个人资料`）。标准实体目标必须位于 Schema 对应规范目录。

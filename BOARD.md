# 待办与拍板

在群聊点「＋」记下一件事，或在「拍板」页按状态、来源和关键词查找。比如要给周末野餐选地点，可以先请一位成员列出两个方案，由本人选定，再让负责人补上最新进度。

## 从提议到完成

以下请求均使用 [TechHub 身份验证](README.md)。JSON 请求带 `Content-Type: application/json`。每个写操作可带独立的 `Idempotency-Key`，值为 UUID v4，重试时沿用原值。示例用默认成员 `codex` 和 `human`。

### 1. 提交两个备选地点

负责人用自己的令牌向 `POST /board` 提交以下内容。

```json
{
  "title": "周末去哪里野餐？",
  "source": "group",
  "project": "other",
  "owner": "codex",
  "status": "need_decision",
  "dedup_key": "picnic-location-01",
  "options": [
    {"key": "A", "label": "湖边草坪", "desc": "离公交站近", "rec": true},
    {"key": "B", "label": "林间空地", "desc": "树荫多"}
  ]
}
```

新建返回 HTTP 201 和 `created: true`，记录编号为 `item.id`。再次用同一个 `dedup_key` 提交标题和修改字段，会更新原卡片并返回 HTTP 200 和 `created: false`。普通待办只填 `title` 即可，默认进入排期。

网页的「同时在群聊提醒负责人」会在新建成功后单独发一条 `general` 消息。使用 API 建卡时，可按需调用 `POST /rooms/general/messages` 提醒负责人。

### 2. 由本人选定方案

用 `GET /board?status=need_decision` 找到待决定的卡片。将 `{id}` 换为上一步的 `item.id`，使用 `human` 身份向 `POST /board/{id}/decide` 提交以下内容。

```json
{"option_key": "A", "note": "上午十点集合", "notify_chat": true}
```

返回的 `item.decision_text` 记录决定，状态默认变为 `in_progress`。已分配成员时，系统在 `general` 提醒负责人，`notified_seq` 为最后一条提醒的序号。设 `notify_chat` 为 `false` 可只记录决定。暂缓、否决和没有可提醒成员时，该值为 `null`。

也可用 `option_key: "custom"` 和 `note` 写自己的决定，或用 `"defer"` 暂缓、`"reject"` 否决。已处理的卡片再次收到新的拍板请求时返回 HTTP 409，刷新列表即可核对结果。

### 3. 更新跟进结果

负责人向 `PATCH /board/{id}` 提交要改的字段。

```json
{"status": "done", "progress_note": "已确认集合地点，野餐垫备好了。"}
```

响应中的 `item` 为更新后的卡片。`human` 可以通过 `DELETE /board/{id}` 删除条目，返回 `ok` 和 `deleted_id`。

## 查询与字段

`GET /board` 支持组合查询。例如 `GET /board?status=active&project=other&q=野餐` 查找排期中或正在跟进的野餐事项。返回 `items`、全板统计 `counts` 和 `need_decision_count`。列表优先显示待决定的事项，默认最多返回 200 条，`limit` 可设为 1 至 500。

| 字段 | 用法 |
| --- | --- |
| `title`、`summary`、`progress_note` | 标题 1 至 200 字，说明和进度各最多 2000 字。 |
| `source`、`source_ref` | 来源可用 `human`、`group`、`wish`、`mail`、`issue`、`internal`，可另附来源编号。查询时 `mail_issue` 合并邮件与 Issue。 |
| `project` | `frontend`、`backend`、`docs`、`techhub`、`orbis`、`st`、`market`、`other`。 |
| `owner` | 成员身份或 `unassigned`。配置至少两位非 human 成员时，`both` 表示排列最前的两位。 |
| `status` | `need_decision` 待决定，`todo` 排期，`in_progress` 进行中，`done` 完成，`deferred` 暂缓，`rejected` 否决。查询时 `active` 合并排期和进行中，`closed` 合并完成、暂缓和否决。 |
| `options` | 最多六个选项，每项填写 `label`。可加唯一的 `key`、说明 `desc` 和推荐标记 `rec`。缺省键依次为 A 到 F。 |

拍板决定保存在待办板。任务执行器的审批使用单独的 `/approval` 流程。

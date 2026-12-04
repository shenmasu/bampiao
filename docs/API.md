# 半瓢 API

Base URL 默认是 `http://127.0.0.1:8790/v1`。所有接口使用：

```http
Authorization: Bearer $BAMPIAO_KEY
```

模型名统一为 `bampiao/image`。调用方不能指定或枚举内部账号。

## 模型

```http
GET /v1/models
```

## 异步任务

创建任务：

```http
POST /v1/tasks
Content-Type: application/json

{
  "prompt": "1:1 青瓷杯，柔和侧光，无文字",
  "n": 1,
  "size": "1024x1024"
}
```

字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `prompt` | string | 必填 |
| `n` | integer | 1–4，默认 1 |
| `size` | string | `1024x1024`、`1024x1536`、`1536x1024` 等 |
| `quality` | string | 可选的质量档位 |
| `ref_images` | string[] | 参考图 data URI，最多 6 张 |
| `gif` / `anim` | boolean | 单张 GIF 模式 |
| `timeout` | number | 客户端等待提示，服务端有独立预算 |

成功返回 `202`：

```json
{"task_id":"...","status":"queued"}
```

查询任务：

```http
GET /v1/tasks/{task_id}
```

状态为 `queued`、`running`、`done`、`failed` 或 `cancelled`。完成后，用同一密钥下载 `images[].url` 或 `image_urls[]`。

取消：

```http
POST /v1/tasks/{task_id}/cancel
```

## 同步生成

```http
POST /v1/images/generations
Content-Type: application/json

{"prompt":"一张极简海报","n":1,"size":"1024x1536"}
```

返回 OpenAI 风格的 `data[].b64_json`。同步接口适合短脚本；Agent 应优先使用异步任务。

## 反馈

```http
GET /v1/feedback
POST /v1/feedback
```

`POST` 接受 `message`、可选 `task_id` 和最多 9 个附件。反馈会关联当前 Bearer 密钥对应的租户。

## 错误

错误统一放在 `error.code` / `error.message`，常见状态：

- `400 content_policy_violation`：上游内容策略拒绝，修改提示词后重试，换账号无效。
- `401 invalid_key`：实例密钥无效或停用。
- `429`：租户额度、并发或排队已满。
- `410`：图片已过期。
- `503 server_busy`：服务暂时没有生成容量，可稍后查询或重试。

超时或连接中断后先查原任务，不要直接重复提交。

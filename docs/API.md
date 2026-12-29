# 半瓢 API

Base URL 默认是 `http://127.0.0.1:8790/v1`。所有接口使用：

```http
Authorization: Bearer $BAMPIAO_KEY
```

模型名为 `bampiao/image` 和 `bampiao/video`。调用方不能指定或枚举内部账号。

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

## 视频任务

创建视频：

```http
POST /v1/videos
Content-Type: application/json

{
  "prompt": "纸鹤穿过雨后竹林，镜头缓慢推进",
  "size": "16:9",
  "seconds": "5"
}
```

`size` 支持 `16:9`、`9:16`、`4:3`、`3:4`、`1:1`、`21:9`，也接受对应像素尺寸；`seconds` 支持 4–30 秒。可带 `first_frame` / `input_reference` 做图生视频，或带 `image_ref` 复用当前租户的历史图片。

成功返回 `202`，响应包含 `id`、`status`、`queue_position` 和 `urls`：

```http
GET /v1/videos/{id}
GET /v1/videos
POST /v1/videos/{id}/cancel
DELETE /v1/videos/{id}
```

任务完成后，`urls.video` 是带签名的原片地址，`urls.preview` 是预览，`urls.thumbnail` 是封面。视频任务由独立 Worker 从号池执行；没有视频账号时，`GET /v1/videos/status` 会返回通道状态。

视频也支持 `GET /v1/videos/status` 查看通道可用性，以及 `remix`、`extend`、`edit` 继续创作。所有任务按实例密钥隔离。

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

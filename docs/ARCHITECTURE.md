# 架构与脱敏边界

半瓢开源版把生图和生视频拆成两条独立链路。两条链路共享实例密钥、网关和网页入口，但各自维护账号库与调度数据库。

## 两条号池

| 能力 | 账号与加密 | 任务账本 | 执行单元 |
|---|---|---|---|
| 生图 | `state/http_accounts.json` + `state/vault.key` | `state/cloud.db` | `image2_bampiao/httpgen/` |
| 生视频 | `video/accounts.enc` + `state/video_vault.key` | `state/video_tasks.db` | `video_worker/` |

图片任务由网关进程内的 HTTP 号池直接执行。视频任务由独立 `video-worker` 容器认领，在 Playwright 浏览器里操作部署者自己的 Muse 会话，生成后回传预览、封面和原片。

## 没有统一资源依赖

默认自托管流程不调用竹林统一资源、生产 SSO、手机验证码后台或小程序桥接。租户身份就是本实例的密钥：

- 图片任务按 `key_id` 隔离额度和任务。
- 视频任务按 `key_id` 隔离，调度内部用 `owner_id` 记录归属，值来自本实例密钥 ID。
- 视频是否可用由实例密钥的 `video_enabled` 决定，默认开启。
- 视频日额度由密钥的 `video_daily_seconds` 决定，`0` 表示不限。

因此不需要外部用户表、白名单表或统一权益接口，部署后只靠本地数据卷就能运行。

## 自托管启动时序

1. `bampiao` 首次启动生成配置、首个实例密钥、主密钥、视频 Worker 令牌和视频号库密钥。
2. 网关加载 `/v1/tasks`、`/v1/videos` 与 Worker 专用接口。
3. 网页进程把 `/bp/v1/videos` 反代到网关，并代理签名视频文件。
4. `video-worker` 等待网关健康后启动，定期导入 `deploy/selfhost/video-inbox/*.json` 到加密号库。
5. Worker 向网关上报账号状态、额度和在线信息，网关据此调度视频任务。

## 接入自己的账号系统

如果外部平台已经有一套账号管理，只需要在部署侧做导入适配：

- 生图账号：调用管理台导入逻辑或写入本实例图片加密号库。
- 视频账号：把 Muse 会话按 `tools/_muse_inbox.py` 的记录格式写入视频收件箱，由 Worker 加密入库。
- 租户：通过 `deploy/selfhost/manage.py add-key` 或管理台创建本实例密钥，再映射给外部用户。

不要让网关直接连接外部账号数据库；账号值只进入本实例加密号库，任务、并发和冷却由半瓢自己的账本管理。这样外部平台可以替换，半瓢主链路不需要改。

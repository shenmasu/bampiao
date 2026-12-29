# Changelog

## Unreleased

- 自托管版加入视频链路：`/v1/videos`、独立视频任务账本、Worker 专用接口、Muse 浏览器 Worker、视频 Web 模式与本地账号收件箱。
- 视频身份改用实例密钥，删除竹林用户白名单、统一资源权益和内部冷存依赖。
- Compose 同时启动 API / 网页 / 管理台与 `video-worker`，首次启动自动生成 Worker 令牌和视频号库密钥。
- 新增本地 Muse 加号助手，登录后写入 `deploy/selfhost/video-inbox/`，由 Worker 自动加密导入。
- 新增视频 API、Worker 调度和自托管启动测试。

## 0.1.0

- 首个公开自托管版本。
- 单个 Docker 容器运行 API、网页画室和管理台。
- 保留账号导入、号池调度、冷却、每日额度、并发和恢复探测。
- 支持多租户实例密钥与网页密钥登录。
- 提供异步 API、同步 API、Agent Skill、任务详情、参考图和反馈。

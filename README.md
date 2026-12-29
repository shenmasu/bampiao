<div align="center">

# 半瓢 · Bampiao

**把自己的 AI 账号，接成一套能由 Agent、网页和多租户密钥共同使用的生图 + 生视频工作台。**

![CI](https://github.com/shenmasu/bampiao/actions/workflows/ci.yml/badge.svg)

[在线体验](https://hezhuzi.com/bp/) · [自托管](#五分钟启动) · [API](docs/API.md) · [架构](docs/ARCHITECTURE.md) · [视频 Worker](video_worker/README.md) · [Releases](https://github.com/shenmasu/bampiao/releases)

</div>

> 弱水三千，我只取半瓢饮。

半瓢是一套可自托管的 AI 媒体生成服务。你提供自己有权使用的账号，半瓢把账号导入、任务排队、失败换号、额度、并发、冷却、多租户实例密钥、网页工作台和管理台包装成稳定接口。

现在包含两条相互独立的生成链路：

- **生图**：HTTP 账号池 + 同步/异步 API、参考图、GIF、局部重绘、额度与并发。
- **生视频**：Muse 浏览器号池 Worker + 视频任务账本、首帧/参考图、预览、封面、续跑与任务查询。

网页、Agent、OpenAI 兼容 API 共用同一个实例密钥和任务系统。项目不附带账号、订阅或额度；默认自托管流程不需要部署者的私有统一资源平台。

它不是 OpenAI、Muse 或 GitHub 的官方产品，与这些公司没有隶属或背书关系。不要共享、转售账号，也不要绕过登录、访问控制、人机验证或频率限制。网页接口可能变化，使用前请自行确认账号、服务条款和所在地区的要求。

## 为什么

- **一套服务，两种媒体**：图片和视频共用租户密钥、管理面和网页入口。
- **账号调度**：多账号选择、额度预占、失败换号、冷却、健康分和恢复探测。
- **长任务可靠**：异步任务、部分成功、参考图持久化、每日额度和并发控制。
- **多租户**：管理员创建实例密钥；每个租户有自己的额度、并发和任务记录。
- **数据在你自己手里**：Docker 卷保存配置、加密账号、任务、图片和视频。
- **默认自托管零私有平台依赖**：使用本实例密钥，不需要竹林 SSO、手机验证码后台、小程序桥接、生产号池或统一资源服务。

## 五分钟启动

需要 Docker 与 Docker Compose。

```bash
git clone https://github.com/shenmasu/bampiao.git
cd bampiao/deploy/selfhost
cp .env.example .env
```

编辑 `.env`，至少替换：

```dotenv
GW_ADMIN_KEY=你的管理台长口令
BAMPIAO_BOOTSTRAP_KEY=bp-你的首个实例密钥
```

启动 API、网页、管理台和视频 Worker：

```bash
docker compose up -d --build
```

默认只监听本机：

- 网页画室：<http://127.0.0.1:8792/bp/>
- 管理台：<http://127.0.0.1:8791/bampiao-manage>
- API：`http://127.0.0.1:8790/v1`

首次使用：

1. 打开管理台，用 `GW_ADMIN_KEY` 登录。
2. 在“号池管理”导入你有权使用的生图账号。
3. 打开网页画室，用 `BAMPIAO_BOOTSTRAP_KEY` 登录。
4. 输入提示词生成图片；切换到“视频”后提交视频任务。

## 加视频账号

视频 Worker 使用部署者自己的 Muse 账号；没有账号时服务仍可启动，视频任务会等待号池。

在宿主机安装登录助手依赖：

```bash
python -m pip install playwright
python -m playwright install chromium
```

打开一个全新的临时浏览器窗口，人工登录自己的 Muse 账号：

```bash
python tools/muse_account_login.py
```

脚本默认把账号记录写入 `deploy/selfhost/video-inbox/`。运行中的 Worker 会自动导入到加密号库，并在导入后删除该 JSON。目录已加入 `.gitignore`，不要把其中的文件提交或发给别人。

视频 Worker 需要容器可访问 `https://muse.ai`，且出口不在中国大陆或香港。详细参数和批量登录见 [视频 Worker 文档](video_worker/README.md)。

## API

Gateway 提供与 Agent Skill 兼容的异步图片接口：

```http
POST /v1/tasks
Authorization: Bearer $BAMPIAO_KEY
Content-Type: application/json

{
  "prompt": "16:9 雨后竹林，现代水墨，留白，无文字",
  "n": 1,
  "size": "1792x1024"
}
```

返回 `202` 和 `task_id`，随后读取：

```http
GET /v1/tasks/{task_id}
Authorization: Bearer $BAMPIAO_KEY
```

视频使用独立任务接口：

```http
POST /v1/videos
Authorization: Bearer $BAMPIAO_KEY
Content-Type: application/json

{
  "prompt": "一只纸鹤穿过雨后的竹林，电影感，镜头缓慢推进",
  "size": "16:9",
  "seconds": "5"
}
```

随后读取 `GET /v1/videos/{id}`，完成后通过返回的签名地址下载视频、预览和封面。多账号调度、并发、失败换号和视频 Worker 都在服务端完成。

也提供同步图片接口 `POST /v1/images/generations`、任务取消、图片下载和反馈接口。完整契约见 [API 文档](docs/API.md)。

## 多租户

管理员可在容器内创建更多实例密钥：

```bash
docker compose exec bampiao \
  python deploy/selfhost/manage.py add-key "朋友或团队成员" \
  --daily 100 --concurrency 2
```

密钥只输出一次。每个租户用同一密钥登录网页或调用 API；管理台能看到租户、任务、用量、失败原因和反馈。把同一个密钥发给多人会失去隔离能力。

## 界面

| 图片模式 | 视频模式 |
|---|---|
| ![图片模式](docs/screenshots/web-studio.png) | ![视频模式](docs/screenshots/web-video.png) |

| 风格选择 | 作品详情 |
|---|---|
| ![风格选择](docs/screenshots/web-styles.png) | ![详情](docs/screenshots/detail.png) |

| 任务队列 | 账号与冷却 |
|---|---|
| ![任务](docs/screenshots/jobs.png) | ![账号](docs/screenshots/accounts.png) |

截图使用示例数据，不包含真实账号或密钥。

## 运行边界

- 你负责提供并维护自己的上游账号；项目不附带账号、订阅或额度。
- 只应按相关服务允许的方式使用账号，不转售账号或提供绕过限制的服务。
- 上游接口与网页协议可能随时调整，升级不保证旧账号状态持续兼容。
- 默认部署只绑本机。公开到互联网前必须加 HTTPS、反向代理和访问控制。
- 账号凭证由实例主密钥加密；主密钥丢失后无法恢复账号池。
- 视频 Worker 默认直连 Muse；本开源包不内置代理订阅。

## 开发

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -r deploy/selfhost/requirements.txt pytest
python -m pip install -r video_worker/requirements.txt
python -m pytest -q
```

公开仓测试覆盖自托管启动、网页与 API、视频任务账本、Worker 令牌、账号收件箱和视频账号调度核心。

## 官方托管版

不想自己维护账号和环境，可以使用作者维护的[云端半瓢](https://hezhuzi.com/bp/)。托管版与本仓库共用主要任务接口，但运营配置、账号池和基础设施不属于本开源项目。

## 许可

源码采用 [MIT License](LICENSE)。第三方依赖与风格资产许可见 [THIRD_PARTY.md](THIRD_PARTY.md)。

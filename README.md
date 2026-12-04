<div align="center">

# 半瓢 · Bampiao

**把自己的 AI 账号，接成一套能由 Agent、网页和多租户密钥共同使用的图像工作台。**

![CI](https://github.com/shenmasu/bampiao/actions/workflows/ci.yml/badge.svg)

[在线体验](https://hezhuzi.com/bp/) · [自托管](#五分钟启动) · [API](#api) · [Agent Skill](skills/cloud-bampiao/SKILL.md) · [Releases](https://github.com/shenmasu/bampiao/releases) · [官网](https://hezhuzi.com/lab/bampiao/)

</div>

> 弱水三千，我只取半瓢饮。

半瓢是一套可自托管的图像生成服务。你提供自己有权使用的账号，半瓢负责把账号接入、任务排队、失败重试、额度、并发、冷却、多租户 API Key、网页工作台和管理台包装成稳定接口。网页、Agent Skill 与 OpenAI 兼容 API 共用同一个任务系统。

它不是 OpenAI 官方产品，与 OpenAI、ChatGPT、GitHub 没有隶属或背书关系。不要共享、转售账号，也不要绕过登录、访问控制、人机验证或频率限制。网页接口可能变化，使用前请自行确认账号、服务条款和所在地区的要求。

![半瓢网页画室](docs/screenshots/web-studio.png)

## 为什么

- **一套服务，多种入口**：网页画室、`/v1` API、Agent Skill、管理台共用任务账本。
- **账号调度**：多账号选择、额度预占、失败换号、冷却、健康分和恢复探测都在服务端完成。
- **长任务可靠**：异步任务、部分成功、参考图持久化、每日额度和并发控制。
- **多租户**：管理员创建实例密钥；每个租户有自己的额度、并发和任务记录。
- **数据在你自己手里**：Docker 卷保存配置、加密账号、任务和图片。
- **从第一天就能维护**：MIT 许可、测试、Docker Compose、明确的数据目录和升级边界。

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

启动：

```bash
docker compose up -d --build
```

默认只监听本机：

- 网页画室：<http://127.0.0.1:8792/bp/>
- 管理台：<http://127.0.0.1:8791/bampiao-manage>
- API：`http://127.0.0.1:8790/v1`

首次使用：

1. 打开管理台，用 `GW_ADMIN_KEY` 登录。
2. 在“号池管理”导入你有权使用的账号。
3. 打开网页画室，用 `BAMPIAO_BOOTSTRAP_KEY` 登录。
4. 输入提示词生成；Agent 使用同一个实例密钥调用 API。

详细配置、HTTPS、备份、升级和限制见 [自托管文档](docs/SELFHOST.md)。

## API

Gateway 提供与现有 Agent Skill 兼容的异步接口：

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

也提供同步接口 `POST /v1/images/generations`、任务取消、图片下载和反馈接口。模型名统一为 `bampiao/image`，由服务端决定内部调度。完整契约见 [API 文档](docs/API.md)。

## 多租户

管理员可在容器内创建更多实例密钥：

```bash
docker compose exec bampiao \
  python deploy/selfhost/manage.py add-key "朋友或团队成员" \
  --daily 100 --concurrency 2
```

密钥只输出一次。每个租户用同一密钥登录网页或调用 API；管理台能看到租户、任务、用量、失败原因和反馈。把同一个密钥发给多人会失去隔离能力。

## 界面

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

## 开发

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -r deploy/selfhost/requirements.txt pytest
python -m pytest -q tests/test_selfhost.py tests/test_web_serve.py
```

## 官方托管版

不想自己维护账号和环境，可以使用作者维护的[云端半瓢](https://hezhuzi.com/bp/)。托管版与本仓库共用主要任务接口，但运营配置、账号池和基础设施不属于本开源项目。

## 许可

源码采用 [MIT License](LICENSE)。第三方依赖与风格资产许可见 [THIRD_PARTY.md](THIRD_PARTY.md)。

# 半瓢自托管部署

## 适用范围

这份部署适合个人、小团队或内部工作台：

- `bampiao` 容器运行 API、网页和管理台。
- `video-worker` 容器运行 Muse 视频浏览器 Worker。
- 一个持久化卷保存配置、两套加密账号、SQLite、图片、视频和反馈。
- 一个管理员管理账号与租户密钥。
- 多个租户通过各自密钥使用网页、图片 API 和视频 API。

默认只绑定本机。不要把未加保护的 8791 管理台直接暴露到公网。

## 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `GW_ADMIN_KEY` | 是 | 管理台登录口令，至少使用长随机字符串 |
| `BAMPIAO_BOOTSTRAP_KEY` | 首次是 | 首个实例密钥，也是网页首次登录密钥 |
| `BAMPIAO_TENANT_NAME` | 否 | 首个租户显示名 |
| `BAMPIAO_TENANT_DAILY_LIMIT` | 否 | 每日图片数，`0` 为不限 |
| `BAMPIAO_TENANT_CONCURRENCY` | 否 | 租户并发，`0` 为不限 |
| `BAMPIAO_VIDEO_MAX_GLOBAL` | 否 | 视频 Worker 全局并发，默认 `4` |
| `BAMPIAO_VIDEO_MAX_RETRIEVAL_GLOBAL` | 否 | 视频取片并发，默认 `2` |
| `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY` | 否 | 图片上游所需的代理 |

实例启动后，`BAMPIAO_BOOTSTRAP_KEY` 只在首次空实例中用于创建密钥。以后修改它不会重置已有密钥。

## 账号

### 图片账号

管理台“号池管理”支持批量导入。用户只能导入自己有权使用的账号，并自行处理验证码、二次验证和地域网络要求。

### 视频账号

视频账号保存在 Worker 的加密号库。部署者在宿主机运行：

```bash
python -m pip install playwright
python -m playwright install chromium
python tools/muse_account_login.py
```

登录完成后，记录写入 `deploy/selfhost/video-inbox/`，运行中的 Worker 会在下一次扫描时导入并删除临时 JSON。视频 Worker 需要可直连 `https://muse.ai`，出口不能是中国大陆或香港。

半瓢会持久化账号健康、冷却、最近使用、额度和失败原因。不要把 `bampiao-data` 卷、账号备份、收件箱 JSON 或主密钥发给别人。

## 数据与备份

Docker Compose 使用命名卷 `bampiao-data`。常见命令：

```bash
docker run --rm -v bampiao-data:/data -v "$PWD":/backup alpine \
  tar -czf /backup/bampiao-data.tgz -C /data .
```

卷里包含：

- `config.toml`
- `state/gateway_keys.json`
- `state/http_accounts.json`
- `state/vault.key`
- `state/video_vault.key`
- `state/video_worker_token`
- `state/video_worker_tokens.json`
- `state/cloud.db`
- `state/video_tasks.db`
- `cloud_images/`、`cloud_refs/`、`feedback/`
- `video/`（视频 Worker 号库、状态、归档和日志）

`vault.key`、`video_vault.key` 与对应账号数据必须一起备份。只恢复其中一部分会导致账号无法解密。

## HTTPS

生产部署应在前面放 Caddy、Nginx 或云负载均衡器：

- `/bp/`、`/bp/assets/` → `127.0.0.1:8792`
- `/v1/` → `127.0.0.1:8790`
- `/bampiao-manage/` → `127.0.0.1:8791`

管理台必须额外加 IP 白名单、VPN 或反向代理身份验证。网页和 API 必须使用 HTTPS。

## 升级

```bash
git pull --ff-only
docker compose build --pull
docker compose up -d
```

升级前备份数据卷。`cloud.db` 和 `video_tasks.db` 会自动迁移；不要用旧镜像打开已迁移的数据卷。

## 多租户密钥

```bash
docker compose exec bampiao python deploy/selfhost/manage.py add-key "Tenant" --daily 50 --concurrency 1
docker compose exec bampiao python deploy/selfhost/manage.py list-keys
```

新增密钥只在命令输出中出现一次。需要撤销或改额度时，在管理台“用户与密钥”页操作。

## 排障

```bash
docker compose logs -f --tail=200
docker compose exec bampiao python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8792/bp/health').read().decode())"
```

账号问题优先看管理台号池状态和最近任务调度轨迹。不要把带账号、Cookie、token 或完整上游错误地址的日志直接贴到公开 Issue。

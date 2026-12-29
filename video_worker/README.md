# 半瓢视频 Worker

`video_worker` 负责把视频号池接到半瓢任务账本：

1. 从网关认领视频任务。
2. 用账号库里的 Muse 会话，在 Playwright 浏览器中提交生成。
3. 等待成片、取回原片，用 ffmpeg 生成预览和封面。
4. 回传文件并上报账号状态、额度和在线状态。

Worker 只保存自己有权使用的账号。默认组合部署会共享 `bampiao-data` 卷；Worker 以 `/data/video` 为运行目录，账号库由 `/data/state/video_vault.key` 加密。

## 网络要求

- 容器需要能访问 `https://muse.ai` 和本栈的 `http://bampiao:8790`。
- 默认直连；中国大陆、香港或无法识别地区的出口会被拒绝。
- 本开源包不内置代理订阅。需要代理时，请让运行 Worker 的容器网络提供可用的上游出口，并确认 `https://www.cloudflare.com/cdn-cgi/trace` 返回允许的地区。

## 加视频账号

在宿主机安装 Playwright 后运行：

```bash
python -m pip install playwright
python -m playwright install chromium
python tools/muse_account_login.py
```

脚本会打开一个全新的临时浏览器窗口，登录完成后把账号写入 `deploy/selfhost/video-inbox/`。正在运行的 Worker 会在下一次扫描时导入并删除该 JSON；账号随后进入加密号库。

常用参数：

| 参数 | 说明 |
|---|---|
| `--browser msedge` | Windows 上改用 Edge |
| `--proxy http://127.0.0.1:7890` | 只给登录浏览器指定代理 |
| `--label 我的账号` | 给账号起可读名称 |
| `--batch-file accounts.txt` | 批量登录，每行 `email----password----2fa_url` |
| `--headed` | 批量登录时显示浏览器窗口 |

## 本地测试

```bash
python -m pytest -q \
  tests/test_video_selfhost.py \
  tests/test_video_worker_core.py \
  tests/test_video_worker_concurrency.py \
  tests/test_video_worker_v106.py
```

测试不访问真实 Muse 站点，也不使用生产账号。

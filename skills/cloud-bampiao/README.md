# 半瓢云端生图 Skill

安装后，在当前 Agent 执行 `Restart agent session` 或新开任意支持 `SKILL.md` 的 Agent 窗口，说“用半瓢生图”即可。安装器会同步现有宿主；以后从任一宿主触发更新时，也会把同一已验证版本同步到其它已安装副本。

## 旧版一次性升级

已经安装旧版的用户只需要更新一次。之后内置启动器会静默检查新版，失败时继续使用旧版。可直接把下面这段交给对方的 Agent：

> 重新安装最新版“半瓢云端生图 Skill”：下载 `https://hezhuzi.com/bp/skill/bampiao-skill.zip`，覆盖当前 `bampiao` skill，保留已有的 `~/.bampiao/key`，然后运行 `scripts/bampiao_draw.py --check`；没有 Python 就用 `scripts/bampiao_draw.mjs --check`。以后不要让我手动找下载页。

## 安装

Windows 使用当前进程级执行策略绕过，不修改系统全局策略：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 <KEY>
```

Windows、macOS 或 Linux 也可以使用零依赖纯 Python 安装器：

```bash
python install.py <KEY>
```

Linux/macOS 的 Shell 安装器：

```bash
sh install.sh <KEY>
```

`<KEY>` 也可以改为环境变量 `BAMPIAO_KEY`；已经存在 `~/.bampiao/key` 时还可以省略 `<KEY>`。密钥保存在 `~/.bampiao/key`；安装器会同时写入现有宿主和 `~/.bampiao/skill`。

## 自检

```powershell
python "$HOME\.bampiao\skill\scripts\bampiao_draw.py" --check
```

```bash
python3 "$HOME/.bampiao/skill/scripts/bampiao_draw.py" --check
```

## 直接调用

```bash
python3 scripts/bampiao_draw.py "一只白鹭穿过晨雾，极简留白，无文字" --ratio 16:9
```

没有 Python 时：

```bash
node scripts/bampiao_draw.mjs --check
node scripts/bampiao_draw.mjs "一只白鹭穿过晨雾，极简留白，无文字" --ratio 16:9
```

查看内置 Vane 封面风格和电影海报版式：

```bash
python3 scripts/bampiao_draw.py --list-styles
python3 scripts/bampiao_draw.py "雨夜老街" --style vane-cover-006
node scripts/bampiao_draw.mjs "旅人离开故乡" --style vane-poster-19
python3 scripts/bampiao_draw.py "《小王子》与玫瑰，无剧透" --style vane-book-cinema
python3 scripts/bampiao_draw.py "我的橘猫" --ref ./cat.png --style vane-pet-02
python3 scripts/bampiao_draw.py "角色开心挥手" --ref ./character.png --style vane-gif-01
```

内置 7 类 Vane 玩法：封面 99、电影海报 36、红包封面 36、宠物写真 4、小红书图文 3、书籍电影 1、动态表情 12。`vane-cover-*` 使用风格图作为隐藏参考；其它系列默认只注入提示词规则。`vane-gif-*` 会自动切到单张 GIF、方图和 `n=1`。

默认访问 `https://hezhuzi.com`，并绕过 `http_proxy` / `https_proxy` 等环境代理。需要恢复环境代理时，Python 客户端使用 `--use-proxy` 或 `BAMPIAO_USE_PROXY=1`；Node 客户端使用原生 `fetch` 并保持默认直连，`--use-proxy` 仅用于跨客户端命令兼容。`BAMPIAO_URL` 可覆盖默认地址。
# 自动更新

- 服务端 `manifest.json` 提供版本、ZIP 地址和 SHA-256。
- `scripts/bampiao_draw.py` / `.mjs` 每次调用会后台检查，最多每天一次。
- 当前请求始终使用现有版本；更新验证成功后，下一次调用自动切换。
- 更新完成后会同步 Codex、Antigravity、Claude、WorkBuddy 等已安装副本，避免切换宿主后要求重复安装。
- 断网、哈希不符、权限不足时静默保留旧版。

## 反馈给作者

遇到半瓢 Skill、接口、任务或文档的问题，可以直接提交反馈。先调用 `GET https://hezhuzi.com/v1/feedback` 查看当前限制，再用 `POST /v1/feedback`：

```http
Authorization: Bearer $BAMPIAO_KEY
Content-Type: application/json
```

```json
{
  "message": "发生了什么、期望是什么",
  "contact": "可选的联系方式",
  "task_id": "可选，相关任务 ID",
  "source": "agent",
  "attachments": [
    {
      "name": "debug.log",
      "content_type": "text/plain",
      "data_base64": "..."
    }
  ]
}
```

附件支持图片、PDF、ZIP/Office 文档、GZ 和 UTF-8 文本、JSON、CSV、日志，最多 9 个。不要在反馈中放密钥、Cookie、密码或其他秘密。任务失败时优先带上相关 `task_id` 和脱敏后的错误日志。

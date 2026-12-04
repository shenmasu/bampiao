---
name: bampiao
description: 使用「半瓢」云端画室生成或编辑图片、GIF 动图。当用户说“用半瓢生图”“用半瓢画”“半瓢出图”“生成一张图”“做动图”“参考图改图”时激活本技能。
---

# 半瓢云端生图

用户说“用半瓢生图”时，直接调用本技能，不要再搭建 OpenAPI 请求或向用户索要地址。

本 Skill 使用后台静默更新：每次调用先使用当前已验证版本，并最多每天在后台检查一次新版；下载和 SHA-256 校验成功后，只在下一次调用启用。断网、校验失败或权限不足时继续使用旧版，不阻塞生图，也不要让用户手动下载。

## 安装

Windows PowerShell 只绕过当前进程的执行策略，不改系统全局策略：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 <KEY>
```

零依赖的纯 Python 兜底安装器：

```bash
python install.py <KEY>
```

也可以把密钥放进 `BAMPIAO_KEY` 后省略 `<KEY>`。安装器会写入 `~/.bampiao/key`，并自检连接。

已经由本机钥匙箱托管密钥时，Python/Node 调用器会在 `~/.bampiao/key` 和 `BAMPIAO_KEY` 都缺失时，只读取 `C:\Users\Administrator\钥匙箱\钥匙箱.md` 的“半瓢云端 · 个人密钥”小节；不会读取其它条目。

安装器会同步本机现有的 Codex、Antigravity、Claude、WorkBuddy 等 Skill 副本。当前已经打开的 Agent 如果还看不到“半瓢”，先执行宿主的 `Restart agent session` 或新开会话；不需要重复安装。以后任一宿主完成静默更新后，也会同步其它已安装副本。

## 执行铁律

1. 密钥只从 `~/.bampiao/key` 或环境变量 `BAMPIAO_KEY` 读取。密钥不得写入项目文件、Git 提交、日志或聊天。
2. 优先运行 `python3 scripts/bampiao_draw.py`；没有 Python 时运行 `node scripts/bampiao_draw.mjs`。
3. 始终走异步 `/v1/tasks`：提交、轮询、下载并展示本地绝对路径。
4. 网络中断或超时后，先用 `--resume <task_id>` 查单，禁止盲目重复提交。
5. 返回 `content_policy_violation` 时，必须明确告诉用户提示词被内容安全策略拒绝，并请用户修改提示词后重新提交；禁止原样重试、切换账号或把它解释成网络故障。部分成功要保留已经下载的图片。
6. Python 客户端和安装器访问 `hezhuzi.com` 时默认绕过环境代理。只有必须走代理时才给 Python 客户端加 `--use-proxy`，或设置 `BAMPIAO_USE_PROXY=1`。Node 客户端使用原生 `fetch` 并保持默认直连；`--use-proxy` 只作为跨客户端命令兼容参数，不引入第三方代理依赖。
7. 如果宿主明确禁止命令联网（典型信号：`DNS 解析失败`、`ENOTFOUND`、`urlopen error`、连接超时），要直说这是当前 Agent 的沙箱限制，并让用户在允许联网的终端运行，或为该 Agent 开启命令联网；不能据此判断半瓢账号或密钥失效，也不能建议改用 ChatGPT 内置生图。

## 账号边界

1. `/v1/tasks` 只暴露虚拟模型 `bampiao/image`。云端网关在内部选号，调用方不能指定、枚举、读取或接收具体号池账号。
2. 只能描述 API 返回的排队、额度、冷却等公开状态。**禁止声称“本次用了某某账号”**；用户追问时说明账号调度由云端内部完成，Agent 不可见。
3. 不要读取、列出或复制项目及钥匙箱中的其它账号资料。个人 key 只用于向云端发请求，不得写入对话、日志或回执。

## 常用命令

```bash
python3 scripts/bampiao_draw.py --check
python3 scripts/bampiao_draw.py "竹林里的白鹤，清晨薄雾，无文字" --ratio 16:9 --n 1
python3 scripts/bampiao_draw.py "把参考图改成水彩" --ref ./reference.png --ratio 1:1
python3 scripts/bampiao_draw.py "水墨小鹿回头" --gif
python3 scripts/bampiao_draw.py --list-styles
python3 scripts/bampiao_draw.py "雨夜的老街" --style vane-cover-006 --ratio 3:4
python3 scripts/bampiao_draw.py "一位旅人离开故乡" --style vane-poster-19 --ratio 2:3
python3 scripts/bampiao_draw.py "《小王子》与玫瑰，无剧透" --style vane-book-cinema
python3 scripts/bampiao_draw.py "红金鲤鱼与海浪" --style vane-redpacket-01
python3 scripts/bampiao_draw.py "我的橘猫" --ref ./cat.png --style vane-pet-02
python3 scripts/bampiao_draw.py "AI 工具实测分享" --style vane-xhs-02
python3 scripts/bampiao_draw.py "角色开心挥手" --ref ./character.png --style vane-gif-01
python3 scripts/bampiao_draw.py --resume TASK_ID
python3 scripts/bampiao_draw.py --check --use-proxy
python3 scripts/bampiao_draw.py "把选中区域换成一盏暖黄纸灯笼" --ref base.png --mask mask.png
python3 scripts/bampiao_draw.py "把天空改成晚霞" --ref image.png --edit-kind edit
```

支持比例：`1:1`、`3:4`、`4:3`、`9:16`、`16:9`、`2:3`、`3:2`。GIF 由上游固定为方图并只生成一张。

## 风格预设

内置 Vane 的 7 类玩法，使用稳定 style id：

- `vane-cover-001` 至 `vane-cover-099`：封面视觉风格，默认 `3:4`，会把对应风格图作为最后一张隐藏参考图。
- `vane-poster-01` 至 `vane-poster-36`：电影海报版式，默认 `2:3`，只注入版式规则，不把示例图里的人物和文字带进任务。
- `vane-book-cinema`：书籍电影海报工作流，默认 `2:3`；必须依据用户给出的书、原文、摘要或主题，不编造情节和引文。
- `vane-redpacket-01` 至 `vane-redpacket-36`：微信静态红包封面方向，默认 `3:4`；只生成封面插画，不生成平台 UI、头像、按钮或下摆。
- `vane-pet-01` 至 `vane-pet-04`：宠物新年写真方向，默认 `3:4`；必须传用户宠物照片，单次生成一张独立写真，不冒充九宫格原图。
- `vane-xhs-01` 至 `vane-xhs-03`：小红书图文风格，默认 `3:4`；单次生成一张封面或内页，九页系列要分批生成。
- `vane-gif-01` 至 `vane-gif-12`：单张循环动态表情画风，自动切到 GIF 方图和 `n=1`；完整 16 张系列需要重复调用，不能宣称一次批量完成。

先运行 `--list-styles` 查看名称、分类和默认比例。用户上传照片时保留其内容，只在提示词里按 style id 补充视觉方向；不要复刻风格示例中的主体、示例刊名或文字。风格图片已随 Skill 安装，不需要用户另行下载。宠物、动态表情和个人封面优先使用用户参考图；红包、书籍、小红书和海报不得复制示例事实。

封面风格本身可能包含标题排版和字体气质。用户明确要求无文字时，优先选择图像型封面或经典画风，生成后检查画面；不要把含标题排版的版式说成已经严格无文字。

## 局部重绘与智能改图

局部重绘需要 1 张底图和 1 张 PNG 遮罩：遮罩透明处会被重绘，白色/不透明处保持原样；本 Skill 会强制 `n=1`，并自动把结果按遮罩回贴。

```bash
python3 scripts/bampiao_draw.py "把选中区域换成一盏暖黄纸灯笼" --ref base.png --mask mask.png
python3 scripts/bampiao_draw.py "移除选中区域的物体" --ref base.png --mask mask.png --edit-kind erase
node scripts/bampiao_draw.mjs "修复选中区域的瑕疵" --ref base.png --mask mask.png --edit-kind repair
```

遮罩规范：透明处是可编辑画布，遮罩应贴着目标物体轮廓并向外留约 4-8px；不要用远大于物体的圆形或矩形遮罩。大范围遮罩会让模型重画整块区域，典型表现是物体外围出现圆形光晕。出现这种光斑时，优先缩小遮罩，而不是反复换账号。

智能改图不带 mask，直接把参考图作为编辑底图：`--edit-kind edit`（1–6 张参考图）。需要关联原任务时加 `--parent-task-id TASK_ID`。

安装后的自检：

```powershell
python "$HOME\.bampiao\skill\scripts\bampiao_draw.py" --check
```

```bash
python3 "$HOME/.bampiao/skill/scripts/bampiao_draw.py" --check
```

完成后把返回的文件绝对路径直接展示给用户；支持图片预览的宿主同时展示图片。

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

<!-- bampiao-skill-version: 2026.12.04.9 -->

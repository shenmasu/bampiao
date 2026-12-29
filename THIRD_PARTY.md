# 第三方许可

半瓢源码采用 [MIT License](LICENSE)。主要运行时依赖：

| 项目 | 用途 | 许可 |
|---|---|---|
| [curl_cffi](https://github.com/lexiforest/curl_cffi) | 访问上游 HTTP 接口 | MIT |
| [cryptography](https://cryptography.io/) | 加密账号池与实例数据 | Apache-2.0 / BSD-3-Clause |
| [Pillow](https://python-pillow.org/) | 参考图处理、尺寸与格式校验 | MIT-CMU |
| [Playwright](https://playwright.dev/) | 视频号池浏览器自动化 | Apache-2.0 |
| [websockets](https://github.com/python-websockets/websockets) | 视频 Worker 长连接 | BSD-3-Clause |
| [FFmpeg](https://ffmpeg.org/) | 视频预览与封面转码 | LGPL-2.1+ / GPL（取决于构建） |
| [Docker](https://www.docker.com/) | 自托管部署 | 各自 Docker 组件许可 |

## Vane 风格目录

`tools/bp_assets/vane/` 的 191 个视觉方向及紧凑预览图衍生自
[VaneAi888/vane-gpt-image-skills](https://github.com/VaneAi888/vane-gpt-image-skills)，固定来源提交
`82cce89548afd91367e8a5286a2e37495ee27824`，MIT License，Copyright (c) 2026 VaneAi888。
上游另有 Copyright (c) 2026 WoYun520 的 MIT 许可声明。

完整第三方声明保存在 `tools/bp_assets/vane/THIRD_PARTY_NOTICES.txt`。仓库不分发上游生成器脚本或原始大型动图。

## 名称

OpenAI、ChatGPT、GitHub 及其他产品或公司名称归各自权利人所有。文中提及仅用于说明兼容对象，不表示隶属、授权或背书。

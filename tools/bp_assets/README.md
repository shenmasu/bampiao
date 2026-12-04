# `/bp/` 前端资产

- `app.css`、`app.js`：画室页面样式与交互，生产页面模板在 `tools/bp_page.html`。
- `style-1.jpg` 至 `style-7.jpg`：上一版画风预设真图。
- `style-8.jpg`、`style-9.jpg`：由既有云端半瓢样例图缩放生成。
- `light-2.jpg` 至 `light-8.jpg`：2026-11-24 通过云端半瓢异步接口逐张生成。
- `light-1.jpg`：自然柔光卡；云端连续两次遇到上游 SSL 中断后，使用既有云端半瓢图片 `style-3.jpg` 的 16:9 裁切版，避免继续消耗额度。
- `insp-01.jpg` 至 `insp-24.jpg`：24 条灵感卡的预览图。21 张于 2026-11-24 通过云端半瓢异步接口生成；`insp-08.jpg`、`insp-11.jpg`、`insp-17.jpg` 两次遇上游超时/SSL 中断后，用既有云端半瓢真图按对应类别裁切补位。
- `insp-01-preview.webp` 至 `insp-24-preview.webp`：由上述原图本地等比缩放生成的 640px 长边 WebP（quality 78），首页和灵感卡优先加载；原图保留给查看、反馈和大图用途。
- `vane/styles.json`：网页与 Agent 共用的 191 项 Vane 风格目录，覆盖封面、海报、红包、宠物、小红书、书籍电影和单张动态表情。
- `vane/vane-cover-*.webp`：从 Vane 九宫格中裁出的封面风格参考，384×512；网页选中后在提交时作为最后一张隐藏参考图。
- `vane/vane-poster-*.webp`、`vane/vane-redpacket-*.webp`、`vane/vane-pet-*.webp`、`vane/vane-xhs-*.webp`、`vane/vane-book-*.webp`：384×512 的静态选择预览，不参与生成参考图。
- `vane/vane-gif-*.webp`：384×384 的 GIF 首帧选择预览；实际任务由上游生成单张循环 GIF。
- `vane/THIRD_PARTY_NOTICES.txt`：风格目录与衍生预览所需的 MIT 许可证和来源声明。
- `ladle.png`、`gzh.png`：从程序内置资源复制，用于作者印记与公众号名片。

新增图片资产必须通过云端半瓢 `https://hezhuzi.com/v1`；密钥只从本机钥匙箱现场读取，不写进仓库。

GIF 画幅实测：请求 `9:16 / 1024×1792` 时，上游返回约 `354×358` 的方图，因此网页端保持锁定比例，并显示“GIF 固定方图”。

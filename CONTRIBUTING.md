# 贡献

1. 一次改动只处理一个明确问题。
2. 新增行为附测试；涉及网页交互时同时检查桌面和窄屏。
3. 不提交账号、密钥、Cookie、生产日志、私有部署地址或生成内容。
4. 不新增账号注册、账号转售、绕过验证或提高上游限制的功能。
5. 提交前运行：

```bash
python -m pytest -q tests/test_selfhost.py tests/test_web_serve.py
node --check tools/bp_assets/app.js
```

外部网页与上游协议变化时，说明复现日期和实际错误语义，不要只写“修好了”。

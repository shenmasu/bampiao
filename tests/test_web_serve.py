"""云端网页版生图站（tools/web_serve.py）的核心逻辑测试。"""
from __future__ import annotations

import importlib.util
import http.client
import io
import json
import sys
import threading
import time
import zipfile
from pathlib import Path

from image2_bampiao import config as cfg_mod

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("web_serve", ROOT / "tools" / "web_serve.py")


def _load_web(tmp_path, monkeypatch, *, phone_login_enabled=None):
    # 让 web_serve 用隔离 data 目录
    (tmp_path / "state").mkdir(exist_ok=True)
    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(tmp_path))
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(tmp_path / "state" / "vault.key"))
    if phone_login_enabled is None:
        monkeypatch.delenv("BAMPIAO_PHONE_LOGIN_ENABLED", raising=False)
    else:
        monkeypatch.setenv(
            "BAMPIAO_PHONE_LOGIN_ENABLED", "1" if phone_login_enabled else "0"
        )
    m = importlib.util.module_from_spec(_spec)
    sys.modules["web_serve"] = m
    _spec.loader.exec_module(m)
    m.DATA = tmp_path
    return m


def test_page_contains_ui(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    app_js = (ROOT / "tools" / "bp_assets" / "app.js").read_text(encoding="utf-8")
    app_css = (ROOT / "tools" / "bp_assets" / "app.css").read_text(encoding="utf-8")
    assert "半瓢画室" in m.PAGE
    assert "✦ 提示词库" in m.PAGE and "随机灵感" in m.PAGE
    assert "画风" in m.PAGE and "光影镜头" in m.PAGE
    assert "开始生成" in m.PAGE and "全部清空" in m.PAGE
    assert "添加参考图" in m.PAGE and "GIF 方图 · 1 张" in m.PAGE
    assert 'id="settings-menu"' in m.PAGE and 'class="nav-pills"' not in m.PAGE
    assert "创作台" not in m.PAGE and "<nav" not in m.PAGE
    assert "已付：" not in m.PAGE and "已附：" not in m.PAGE
    assert "← 返回画室" in m.PAGE and "复制密钥" in m.PAGE
    assert "显示密钥" in m.PAGE and "powerShell" not in m.PAGE
    assert 'powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 "__BAMPIAO_KEY__"' in m.PAGE
    assert 'python install.py "__BAMPIAO_KEY__"' in m.PAGE
    assert "Restart agent session" in m.PAGE and "不要重复安装" in m.PAGE
    assert 'id="lb-viewport"' in m.PAGE and 'id="lb-zoom-in"' in m.PAGE
    assert 'id="lb-rotate"' in m.PAGE and 'id="lb-flip"' in m.PAGE
    assert 'id="inpaint-stage"' in m.PAGE and 'id="inpaint-mask-canvas"' in m.PAGE
    assert 'data-inpaint-tool="hand"' in m.PAGE and 'id="inpaint-submit"' in m.PAGE
    assert "enterInpaintMode" in app_js and "inpaintMaskDataUrl" in app_js
    assert "/bp/assets/style-1.jpg" in app_js
    assert 'id="style-family-tabs"' in m.PAGE and "封面 99" in m.PAGE and "海报 36" in m.PAGE
    assert "loadVaneStyleCatalog" in app_js and "use_image_as_reference" in app_js
    assert "/bp/assets/vane/styles.json" in app_js
    assert "autoCoverSize" in app_js and "body.size = STATE.size" in app_js
    assert "红包 36" in m.PAGE and "宠物 4" in m.PAGE and "小红书 3" in m.PAGE
    assert "书影" in m.PAGE and "GIF 12" in m.PAGE and "style?.gif" in app_js
    assert "/v1/tasks" in m.PAGE and "data-feedback-mount" in m.PAGE
    assert "附件" in m.PAGE and "接入 AI" in m.PAGE
    assert "一句话安装" in m.PAGE and "bampiao-skill.zip" in m.PAGE
    assert 'class="guide-primary-action"' in m.PAGE and 'id="copy-ai-install"' in m.PAGE
    assert "replaceAll('__BAMPIAO_KEY__', String(KEY || ''))" in app_js
    assert ".guide-wrap, .guide-grid, .guide-card, .guide-card-head, .code-block { min-width: 0" in app_css
    assert "#copy-ai-install.guide-copy-primary { position: static" in app_css
    assert "white-space: pre-wrap" in app_css and "overflow-wrap: anywhere" in app_css
    assert 'id="login-form"' not in m.PAGE and 'id="key-input"' not in m.PAGE
    assert "guest-showcase" in m.PAGE
    assert "usage-ribbon" not in m.PAGE and "data-guest-use" not in m.PAGE
    assert 'id="qr-modal"' in m.PAGE and 'id="welcome-modal"' in m.PAGE
    assert "proto-bar" not in m.PAGE and "proto-bar" not in app_css
    assert "复制密钥" in m.PAGE and "发送指令" in m.PAGE and "对话生图" in m.PAGE
    assert "lb-loading" in m.PAGE
    assert "把问题留给我" in m.PAGE
    assert "反馈" in m.PAGE
    assert '<link rel="icon" type="image/png" href="__LOGO__">' in m.PAGE
    assert m.PAGE_VERSION == "cloud-web-2026.12.29-v24"
    assert '/bp/assets/video.js' in m.PAGE and '/bp/assets/video.css' in m.PAGE
    assert "video.js" in m.ASSET_NAMES and "video.css" in m.ASSET_NAMES
    assert "bp_convs_" not in m.PAGE
    assert "hydrateTaskCard(task, card)" in app_js
    assert "loadTasks({ poll: true })" in app_js
    assert "/v1/tasks?limit=24" in app_js
    assert "/bp/zip/" in app_js and "downloadTaskZip" in app_js
    assert "已恢复提示词与原参数" in app_js
    assert "openRefLightbox" in app_js
    assert "setLightboxImageSource" in app_js
    assert "failureSummary" in app_js and "云端连接暂时中断" in app_js
    assert "CONTENT_POLICY_VIOLATION" in app_js
    assert "task.action_required === 'revise_prompt'" in app_js
    assert "resetComposer" in app_js and "输入条件已清空" in app_js
    assert "hideTask(replaceTaskId)" in app_js
    assert 'data-act="remix"' in app_js and 'data-act="copy"' in app_js
    assert 'data-menu="fb"' in app_js
    assert 'data-menu="dl"' in app_js and 'data-menu="ref"' in app_js
    assert 'data-menu="remix"' not in app_js and 'data-menu="copy"' not in app_js
    assert "GIF 方图 · 1 张" in m.PAGE
    assert 'id="lb-download-all"' in m.PAGE and 'id="lb-more-btn"' in m.PAGE
    assert m.PAGE.count('id="lb-use-ref"') == 1
    assert m.PAGE.count('id="lb-remix"') == 1
    assert 'id="lb-feedback"' in m.PAGE
    assert "queue_position" in app_js and "attempt_count" in app_js
    assert "部分完成" in app_js and "切换通道重试" in app_js
    assert "/bp/auth/qr/start" in app_js and "/bp/auth/qr/poll" in app_js
    assert "MOBILE_WECHAT_LOGIN" in app_js
    assert "/bp/auth/wechat/mobile/start" in app_js
    assert "MOBILE_MINI_WEB_LOGIN" in app_js
    assert "/bp/auth/mini/start" in app_js
    assert "['release', 'trial', 'develop'].includes(miniEnv)" in app_js
    assert "GUEST_SAMPLE_INDICES = [0, 2, 4, 8, 12, 15, 17, 18]" in app_js
    assert "const assetName = `insp-${String(index + 1).padStart(2, '0')}`" in app_js
    assert "item.preview = `/bp/assets/${assetName}-preview.webp`" in app_js
    assert '".webp": "image/webp"' in (ROOT / "tools" / "web_serve.py").read_text(encoding="utf-8")
    assert "fetchpriority" in app_js and "decoding=\"async\"" in app_js
    assert "self_redirect" in app_js and "login_type" in app_js
    assert "event.origin !== QR_CALLBACK_ORIGIN" in app_js
    assert "event.data.state === QR_STATE" in app_js
    assert "if (STATE.invite && mobileLoginError !== '1' && miniWebLoginError !== '1') await openQrLogin();" in app_js
    assert "bp_session" in (ROOT / "tools" / "web_serve.py").read_text(encoding="utf-8")
    assert "localStorage.getItem('bp_key')" not in app_js
    assert "grid-template-rows: 0fr" in app_css and "prefers-reduced-motion" in app_css
    assert "transition: all" not in app_css
    assert "contain-intrinsic-size: auto 420px" in app_css
    assert ".task-grid .art-card" in app_css and "min-width: 0" in app_css
    assert "@media (max-width: 420px)" in app_css and ".brand > span:last-child" in app_css
    assert "data-menu=\"zip\"" in app_js and "下载全部" in app_js
    assert "if (!existing.size) grid.innerHTML = ''" in app_js
    assert app_js.index("grid.appendChild(card);") < app_js.index(
        "if (needsHydration) hydrateTaskCard(task, card);"
    )
    assert "BampiaoFeedback" in app_js
    assert "GUEST_SAMPLE_INDICES = [0, 2, 4, 8, 12, 15, 17, 18]" in app_js
    assert "self_redirect" in app_js and "login_type" in app_js
    assert "event.origin !== QR_CALLBACK_ORIGIN" in app_js
    assert "event.data.state === QR_STATE" in app_js
    assert "/bp/auth/phone/send" in app_js and "/bp/auth/phone/verify" in app_js
    assert "验证码已生成，请向管理员获取" in app_js
    assert 'id="login-method-toggle"' in m.PAGE and "setLoginMethod" in app_js
    assert "resetPhoneLoginState" in app_js and "digits.startsWith('86') && digits.length > 11" in app_js
    assert "PHONE_SEND_SEQ" in app_js and "PHONE_VERIFY_SEQ" in app_js
    assert "PHONE_REQUEST_SEQ" not in app_js
    assert ".phone-login-status.is-error" in app_css and ".login-method-toggle" in app_css
    assert 'name="phone-login-enabled" content="__PHONE_LOGIN_ENABLED__"' in m.PAGE
    assert 'id="login-method-toggle" type="button" hidden' in m.PAGE
    assert "PHONE_LOGIN_ENABLED && method === 'phone'" in app_js
    assert "$('#login-method-toggle').hidden = !PHONE_LOGIN_ENABLED" in app_js
    assert "empty-gallery" in app_js and ".empty-gallery" in app_css
    assert "${prompt.value.trim().length} 字" in app_js
    assert "服务器为您保存" in app_js
    assert "object-fit: cover" in app_css and "img.is-zoomed" in app_css
    assert ">反馈</button>" in m.PAGE and "带图反馈" not in m.PAGE
    assert ".demo-card { position: relative; width: 100%; padding: 0;" in app_css
    assert ".preset-card, .visual-card { position: relative; aspect-ratio: 1; padding: 0;" in app_css
    assert ".drawer-panel:not(.is-open) { padding-top: 0; padding-bottom: 0;" in app_css
    assert "填入重画" not in app_js and "复制描述" not in app_js
    rendered = m._render_page()
    assert "__LOGO__" not in rendered
    assert "__PAGE_VERSION__" not in rendered
    assert m.PAGE_VERSION in rendered
    assert m.PHONE_LOGIN_ENABLED is False
    assert 'name="phone-login-enabled" content="0"' in rendered
    assert len(list((ROOT / "tools" / "bp_assets").glob("insp-*.jpg"))) == 24


def test_phone_login_can_be_explicitly_reenabled(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch, phone_login_enabled=True)
    rendered = m._render_page()
    assert m.PHONE_LOGIN_ENABLED is True
    assert 'name="phone-login-enabled" content="1"' in rendered


def test_mobile_wechat_login_sets_pending_cookie_and_session(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    state = "wxstate_test"

    def upstream_start(*_args, **_kwargs):
        return {
            "state": state,
            "authorize_url": (
                "https://open.weixin.qq.com/connect/oauth2/authorize"
                "?appid=wx-test&response_type=code&scope=snsapi_userinfo&state="
                + state
            ),
            "expire_at": time.time() + 600,
        }

    m._http_json = upstream_start
    m._QR_TRANSACTIONS.clear()
    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/bp/auth/wechat/mobile/start?invite=invite-1")
        response = connection.getresponse()
        response.read()
        assert response.status == 302
        assert response.getheader("Location", "").startswith(
            "https://open.weixin.qq.com/connect/oauth2/authorize?"
        )
        cookie = next(
            value
            for name, value in response.getheaders()
            if name.lower() == "set-cookie" and value.startswith("bp_wx_tx=")
        ).split(";", 1)[0]
        assert any(
            tx["state"] == state and tx["invite"] == "invite-1"
            for tx in m._QR_TRANSACTIONS.values()
        )

        def upstream_exchange(*_args, **_kwargs):
            return {
                "session_token": "sess_mobile",
                "user_id": "u_mobile",
                "userInfo": {"nickname": "手机微信用户", "avatar": ""},
            }

        m._http_json = upstream_exchange
        monkeypatch.setattr(
            m.gateway,
            "ensure_zhulin_user_key",
            lambda *_args, **_kwargs: {
                "keyrec": {
                    "id": "key-mobile",
                    "zhulin_user_id": "u_mobile",
                    "zhulin_nickname": "手机微信用户",
                    "zhulin_avatar": "",
                    "user_group_id": "free",
                }
            },
        )
        connection.request(
            "GET",
            "/bp/auth/wechat/mobile/callback?code=code-1&state=" + state,
            headers={"Cookie": cookie},
        )
        callback = connection.getresponse()
        callback.read()
        assert callback.status == 302
        assert callback.getheader("Location") == "/bp/?wechat_mobile=1"
        callback_headers = callback.getheaders()
        assert any(
            name.lower() == "set-cookie"
            and value.startswith("bp_session=")
            and "HttpOnly" in value
            for name, value in callback_headers
        )
        assert any(
            name.lower() == "set-cookie"
            and value.startswith("bp_wx_tx=")
            and "Max-Age=0" in value
            for name, value in callback_headers
        )
        connection.close()
    finally:
        server.shutdown()
        server.server_close()


def test_mobile_mini_handoff_redirects_and_sets_session(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        launch_calls = []
        m._http_json = lambda url, **_kwargs: launch_calls.append(url) or {
            "url_link": "https://wxaurl.cn/test-mini-link",
            "env_version": "release",
        }
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/bp/auth/mini/start?invite=invite-2&env=trial")
        response = connection.getresponse()
        response.read()
        assert response.status == 302
        assert response.getheader("Location") == "https://wxaurl.cn/test-mini-link"
        assert "env=trial" in launch_calls[0]

        m._http_json = lambda *_args, **_kwargs: {
            "session_token": "sess_mini_web",
            "user_id": "u_mini_web",
            "userInfo": {"nickname": "小程序用户", "avatar": ""},
            "invite": "invite-2",
        }
        monkeypatch.setattr(
            m.gateway,
            "ensure_zhulin_user_key",
            lambda *_args, **_kwargs: {
                "keyrec": {
                    "id": "key-mini-web",
                    "zhulin_user_id": "u_mini_web",
                    "zhulin_nickname": "小程序用户",
                    "zhulin_avatar": "",
                    "user_group_id": "free",
                }
            },
        )
        connection.request("GET", "/bp/auth/mini/callback?code=handoff-code")
        callback = connection.getresponse()
        callback.read()
        assert callback.status == 302
        assert callback.getheader("Location") == "/bp/?mini_web=1"
        assert any(
            name.lower() == "set-cookie"
            and value.startswith("bp_session=")
            and "HttpOnly" in value
            for name, value in callback.getheaders()
        )
        connection.close()
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_post_over_body_limit_returns_413(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.putrequest("POST", "/bp/me")
        connection.putheader("Content-Length", str((32 << 20) + 1))
        connection.endheaders()
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        assert response.status == 413
        assert payload["code"] == "body_too_large"
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_phone_auth_endpoints_reject_when_hidden(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path in ("/bp/auth/phone/send", "/bp/auth/phone/verify"):
            body = json.dumps({"phone": "13800138000", "code": "123456"}).encode("utf-8")
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request(
                "POST",
                path,
                body=body,
                headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
            )
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            assert response.status == 403
            assert payload["code"] == "phone_login_disabled"
            assert "微信扫码" in payload["error"]
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_auth_and_me(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    cfg = cfg_mod.Config(path=tmp_path / "config.toml", data_dir=tmp_path, http_pool_enabled=True)
    from image2_bampiao import gateway
    rec = gateway.add_key(cfg, "测试朋友", daily=10, concurrency=1)
    got = m._auth(rec["key"])
    assert got and got["name"] == "测试朋友"
    me = m._me(got)
    assert me["name"] == "测试朋友" and me["used"] == 0 and me["limit"] == 10
    assert me["concurrency"] == 1 and not me["unlimited"]
    assert m._auth("bp-wrong") is None


def test_me_uses_task_usage_and_zero_as_unlimited(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    cfg = cfg_mod.Config(path=tmp_path / "config.toml", data_dir=tmp_path, http_pool_enabled=True)
    from image2_bampiao import gateway
    from image2_bampiao.cloud import tasks
    rec = gateway.add_key(cfg, "朋友", daily=5, concurrency=1)
    db = tasks.database_path(cfg)
    tasks.record_usage(db, key_id=rec["id"], img_delta=2)
    running = tasks.create_task(
        db,
        key_id=rec["id"],
        key_name=rec["name"],
        prompt="运行中",
        n=1,
        source="web",
    )
    tasks.create_task(
        db,
        key_id=rec["id"],
        key_name=rec["name"],
        prompt="排队中",
        n=1,
        source="web",
    )
    tasks.mark_running(db, running)
    me = m._me(rec)
    assert me["used"] == 2 and me["running"] == 1 and me["queued"] == 1
    assert me["video_enabled"] is True
    gateway.set_limit(cfg, rec["id"], daily=0, concurrency=0)
    me = m._me(rec)
    assert me["unlimited"] is True and me["concurrency_unlimited"] is True


def test_bearer_auth_header_only(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    headers = {"Authorization": "Bearer bp-test-value"}
    assert m._bearer(headers) == "bp-test-value"
    assert m._bearer({}) == ""


def test_bp_me_uses_authorization_header(tmp_path, monkeypatch):
    m = _load_web(tmp_path, monkeypatch)
    cfg = cfg_mod.Config(path=tmp_path / "config.toml", data_dir=tmp_path, http_pool_enabled=True)
    from image2_bampiao import gateway
    rec = gateway.add_key(cfg, "HTTP 朋友", daily=8, concurrency=2)
    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request(
            "POST",
            "/bp/me",
            headers={"Authorization": "Bearer " + rec["key"]},
        )
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert payload["ok"] is True
        assert payload["name"] == "HTTP 朋友"
        connection.close()

        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("POST", "/bp/me")
        response = connection.getresponse()
        assert response.status == 401
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_asset_route_serves_whitelisted_files_and_rejects_traversal(tmp_path, monkeypatch):
    """页面资源走 /bp/assets/ 白名单；路径穿越与未知文件一律 404。"""
    m = _load_web(tmp_path, monkeypatch)
    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("GET", "/bp/assets/style-1.jpg")
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200
        assert response.getheader("Content-Type") == "image/jpeg"
        assert body[:2] == b"\xff\xd8"  # JPEG magic
        connection.close()

        for name, content_type in (
            ("app.css", "text/css; charset=utf-8"),
            ("app.js", "text/javascript; charset=utf-8"),
            ("style-9.jpg", "image/jpeg"),
            ("insp-01.jpg", "image/jpeg"),
            ("vane/styles.json", "application/json; charset=utf-8"),
            ("vane/vane-cover-001.webp", "image/webp"),
            ("vane/vane-redpacket-01.webp", "image/webp"),
            ("vane/vane-gif-01.webp", "image/webp"),
        ):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("GET", "/bp/assets/" + name)
            response = connection.getresponse()
            assert response.status == 200
            assert response.getheader("Content-Type") == content_type
            assert response.read()
            connection.close()

        assert "insp-01.jpg" in m.ASSET_NAMES and "insp-24.jpg" in m.ASSET_NAMES
        assert "vane/styles.json" in m.ASSET_NAMES
        assert "vane/vane-cover-099.webp" in m.ASSET_NAMES
        assert "vane/vane-redpacket-36.webp" in m.ASSET_NAMES
        assert "vane/vane-gif-12.webp" in m.ASSET_NAMES

        for bad in ("/bp/assets/../web_serve.py", "/bp/assets/unknown.jpg", "/bp/assets/style-1.jpg?x=1"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("GET", bad)
            response = connection.getresponse()
            response.read()
            # ?x=1 合法（query 被剥离）；其余 404
            assert response.status == (200 if "?x=1" in bad else 404)
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_task_zip_requires_auth_owner_and_live_images(tmp_path, monkeypatch):
    """单任务 ZIP 只导出当前 key 名下已完成、未过期的真实文件。"""
    m = _load_web(tmp_path, monkeypatch)
    cfg = cfg_mod.Config(path=tmp_path / "config.toml", data_dir=tmp_path, http_pool_enabled=True)
    from image2_bampiao import gateway
    from image2_bampiao.cloud import tasks

    tasks.initialize(tasks.database_path(cfg))
    owner = gateway.add_key(cfg, "ZIP 主人", daily=10, concurrency=2)
    stranger = gateway.add_key(cfg, "ZIP 旁人", daily=10, concurrency=2)
    db = tasks.database_path(cfg)
    task_id = tasks.create_task(
        db,
        key_id=owner["id"],
        key_name=owner["name"],
        prompt="不会写入 ZIP 文件名的提示词",
        n=3,
        size="1024x1024",
        status="done",
        source="web",
    )
    image_dir = tmp_path / "cloud_images" / "owner" / "20261125"
    image_dir.mkdir(parents=True)
    first = image_dir / f"{task_id}_0.png"
    second = image_dir / f"{task_id}_1.gif"
    first.write_bytes(b"png-one")
    second.write_bytes(b"GIF89a-two")
    tasks.add_task_images(
        db,
        task_id,
        [
            {
                "idx": 0,
                "path": first.relative_to(tmp_path).as_posix(),
                "width": 1024,
                "height": 1024,
                "bytes": first.stat().st_size,
                "expires_at": time.time() + 3600,
            },
            {
                "idx": 1,
                "path": second.relative_to(tmp_path).as_posix(),
                "width": 640,
                "height": 640,
                "bytes": second.stat().st_size,
                "expires_at": time.time() + 3600,
            },
            {
                "idx": 2,
                "path": (image_dir / "gone.png").relative_to(tmp_path).as_posix(),
                "width": 1024,
                "height": 1024,
                "bytes": 7,
                "expires_at": time.time() - 1,
            },
        ],
    )

    empty_id = tasks.create_task(
        db,
        key_id=owner["id"],
        key_name=owner["name"],
        prompt="空任务",
        n=1,
        status="done",
        source="web",
    )
    running_id = tasks.create_task(
        db,
        key_id=owner["id"],
        key_name=owner["name"],
        prompt="未完成",
        n=1,
        status="running",
        source="web",
    )

    server = m.ThreadingHTTPServer(("127.0.0.1", 0), m.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(path, key=""):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        headers = {"Authorization": "Bearer " + key} if key else {}
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        body = response.read()
        status = response.status
        response_headers = {name.lower(): value for name, value in response.getheaders()}
        connection.close()
        return status, response_headers, body

    try:
        status, _, _ = request(f"/bp/zip/{task_id}")
        assert status == 401

        status, _, _ = request(f"/bp/zip/{task_id}", stranger["key"])
        assert status == 404

        for path in (f"/bp/zip/{empty_id}", f"/bp/zip/{running_id}"):
            status, _, _ = request(path, owner["key"])
            assert status == 404

        status, headers, body = request(f"/bp/zip/{task_id}", owner["key"])
        assert status == 200
        assert headers["content-type"] == "application/zip"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["content-disposition"] == (
            f'attachment; filename="bampiao-{task_id}.zip"'
        )
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert archive.namelist() == [
                f"{task_id}-01.png",
                f"{task_id}-02.gif",
            ]
            assert archive.read(f"{task_id}-01.png") == b"png-one"
            assert archive.read(f"{task_id}-02.gif") == b"GIF89a-two"
        assert "提示词" not in headers["content-disposition"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_bearer_and_session_follow_key_disable(tmp_path, monkeypatch):
    web = _load_web(tmp_path, monkeypatch)
    cfg = web._cfg()
    rec = web.gateway.add_key(cfg, "session test")
    handler = object.__new__(web.H)
    payload = {"key_id": rec["id"]}
    monkeypatch.setattr(handler, "_session_payload", lambda: payload)
    assert handler._session_key()["id"] == rec["id"]
    payload["zhulin_user_id"] = "unexpected-user"
    assert handler._session_key() is None
    del payload["zhulin_user_id"]
    assert web.gateway.set_enabled(cfg, rec["id"], False) == 1
    assert web._auth(rec["key"]) is None
    assert handler._session_key() is None


def test_me_counts_active_tasks_outside_recent_page(tmp_path, monkeypatch):
    web = _load_web(tmp_path, monkeypatch)
    cfg = web._cfg()
    key = web.gateway.add_key(cfg, "long history")
    db = web.task_store.database_path(cfg)
    for kid, status in ((key["id"], "running"), (key["id"], "queued"), ("other", "running")):
        web.task_store.create_task(db, key_id=kid, prompt="active", status=status, created_at=1)
    for _ in range(200):
        web.task_store.create_task(db, key_id=key["id"], prompt="finished", status="done", created_at=2)
    assert web.task_store.count_active_tasks(db) == (2, 1)
    info = web._me(key)
    assert (info["running"], info["queued"]) == (1, 1)

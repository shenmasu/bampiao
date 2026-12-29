from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


@dataclass
class WorkerConfig:
    worker_id: str = "video-1"
    cloud_base_url: str = "http://bampiao:8790"
    worker_token_file: Path = Path("secrets/worker_token")
    base_dir: Path = Path("/data/video")
    vault_dir: Path = Path("/data/video/vault")
    vault_key_file: Path = Path("/data/state/video_vault.key")
    inbox_dir: Path = Path("/data/video/inbox")
    state_dir: Path = Path("/data/video/state")
    archive_dir: Path = Path("/data/video/archive")
    log_dir: Path = Path("/data/video/logs")
    mihomo_control_url: str = "http://127.0.0.1:17990"
    mihomo_secret_file: Path = Path("/data/video/secrets/mihomo_ctrl.secret")
    pin_base_port: int = 17881
    pin_count: int = 12
    proxy_enabled: bool = False
    muse_site: str = "https://muse.ai"
    muse_transport: str = "hatch"
    trace_url: str = "https://www.cloudflare.com/cdn-cgi/trace"
    egress_country: str = ""
    egress_cache_seconds: int = 60
    egress_retry_seconds: int = 600
    full_retry_seconds: int = 6 * 3600
    max_per_account: int = 2
    max_global: int = 12
    max_retrieval_global: int = 6
    claim_batch_size: int = 4
    pool_revision_interval: float = 15.0
    watchdog_seconds: int = 300
    memory_safe_limit: int = 24
    memory_limit_bytes: int = 6 * 1024 * 1024 * 1024
    memory_pause_expand_bytes: int = 4831838208
    memory_stop_generation_bytes: int = 5583457484
    memory_drain_bytes: int = 6120328396
    heartbeat_interval: float = 20.0
    heartbeat_timeout: float = 10.0
    lease_seconds: int = 120
    pool_interval: float = 60.0
    health_probe_interval: float = 900.0
    contract_canary_interval: float = 12 * 3600.0
    keepalive_interval: float = 600.0
    relogin_interval: float = 300.0
    inbox_scan_interval: float = 30.0
    inbox_stale_seconds: int = 600
    archive_ttl_days: int = 7
    claim_wait_seconds: int = 20
    send_confirm_seconds: float = 25.0
    send_giveup_seconds: float = 60.0
    send_reclick: bool = False
    stop_confirm_seconds: float = 3.0
    attachment_settle_seconds: float = 3.0
    attachment_ready_grace_seconds: float = 8.0
    input_upload_settle_seconds: float = 3.0
    download_timeout_seconds: float = 20.0
    generation_timeout_seconds: float = 420.0
    viewer_timeout_seconds: float = 20.0
    refetch_delays: tuple[float, ...] = (1.0, 5.0, 15.0)
    upload_retry_delays: tuple[float, ...] = (5.0, 15.0, 45.0)
    upload_max_attempts: int = 4
    unknown_backoff_seconds: float = 2.0
    upload_limit_bytes: int = 60 * 1024 * 1024
    user_bubble_selector: str = '[class*="bg-chat-user-bubble"]'
    agent_bubble_selector: str = (
        'div[class*="hatch-chat-groupable-bubble"]'
        '[class*="hatch-agent-bubble-bg"]'
    )
    attachment_selector: str = (
        '[data-testid="hatch-chat-attachment-presentation-video"]'
    )
    textarea_selector: str = "textarea"
    send_button_selector: str = (
        'button[data-testid*="send"],button[aria-label*="发送"],'
        'button[aria-label*="Send"]'
    )
    file_input_selector: str = 'input[type="file"]'
    stop_selector: str = (
        '[data-testid="hatch-composer-stop-button"],'
        'button[aria-label*="Stop"],button[aria-label*="停止"]'
    )
    video_wrapper_selector: str = "[data-hatch-video-wrapper]"
    video_dialog_selector: str = "[role=dialog]"
    channel_question_reply: str = (
        "请使用内置视频生成通道直接生成视频，不要提问，按我给出的提示词、比例和时长完成。"
    )
    generation_prompt_suffix: str = "请直接生成视频，不要提问。"
    browser_headless: bool = True
    browser_channel: str = ""
    extra: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if int(self.max_global) < 1:
            raise ValueError("max_global must be >= 1")
        if int(self.max_global) > int(self.memory_safe_limit):
            raise ValueError("max_global must not exceed memory_safe_limit")
        if int(self.max_retrieval_global) < 0:
            raise ValueError("max_retrieval_global must be >= 0")
        if int(self.claim_batch_size) < 1:
            raise ValueError("claim_batch_size must be >= 1")
        if int(self.memory_limit_bytes) > 0:
            if not (0 < int(self.memory_pause_expand_bytes) < int(self.memory_stop_generation_bytes) < int(self.memory_drain_bytes) <= int(self.memory_limit_bytes)):
                raise ValueError("invalid memory watermark thresholds")

    @property
    def ledger_path(self) -> Path:
        return self.state_dir / "worker.db"

    @property
    def governance_db_path(self) -> Path:
        return self.state_dir / "pool_governance.db"

    @property
    def drift_evidence_dir(self) -> Path:
        return self.state_dir / "drift_evidence"

    @property
    def rules_override_path(self) -> Path:
        return self.state_dir / "rules" / "muse_rules.json"

    @property
    def drift_reports_dir(self) -> Path:
        return self.state_dir / "drift_reports"

    @property
    def contract_canary_path(self) -> Path:
        return self.state_dir / "contract_canary_last.json"

    @property
    def vault_path(self) -> Path:
        return self.vault_dir / "accounts.enc"

    def ensure_dirs(self) -> None:
        for path in (
            self.base_dir,
            self.vault_dir,
            self.inbox_dir,
            self.state_dir,
            self.archive_dir,
            self.log_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)
        for path in (self.vault_dir, self.inbox_dir, self.state_dir):
            try:
                path.chmod(0o700)
            except OSError:
                pass

    def proxy_url_for_slot(self, slot: int) -> str:
        return f"http://127.0.0.1:{self.pin_base_port + slot}"

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        base = Path(os.environ.get("BAMPIAO_VIDEO_BASE", "/data/video"))
        cfg = cls(
            worker_id=os.environ.get("BAMPIAO_WORKER_ID", "video-1"),
            cloud_base_url=os.environ.get(
                "BAMPIAO_CLOUD_BASE_URL", "http://bampiao:8790"
            ).rstrip("/"),
            worker_token_file=Path(
                os.environ.get(
                    "BAMPIAO_WORKER_TOKEN_FILE", str(base / "secrets/worker_token")
                )
            ),
            base_dir=base,
            vault_dir=Path(os.environ.get("BAMPIAO_VAULT_DIR", str(base / "vault"))),
            vault_key_file=Path(
                os.environ.get(
                    "BAMPIAO_VAULT_KEY_FILE", str(base / "secrets/vault.key")
                )
            ),
            inbox_dir=Path(os.environ.get("BAMPIAO_INBOX_DIR", str(base / "inbox"))),
            state_dir=Path(os.environ.get("BAMPIAO_STATE_DIR", str(base / "state"))),
            archive_dir=Path(
                os.environ.get("BAMPIAO_ARCHIVE_DIR", str(base / "archive"))
            ),
            log_dir=Path(os.environ.get("BAMPIAO_LOG_DIR", str(base / "logs"))),
            mihomo_control_url=os.environ.get(
                "BAMPIAO_MIHOMO_CONTROL_URL", "http://127.0.0.1:17990"
            ),
            mihomo_secret_file=Path(
                os.environ.get(
                    "BAMPIAO_MIHOMO_SECRET_FILE",
                    str(base / "secrets/mihomo_ctrl.secret"),
                )
            ),
            pin_base_port=_env_int("BAMPIAO_PIN_BASE_PORT", 17881),
            pin_count=_env_int("BAMPIAO_PIN_COUNT", 12),
            proxy_enabled=os.environ.get("BAMPIAO_PROXY_ENABLED", "0") not in (
                "0",
                "false",
                "False",
            ),
            muse_site=os.environ.get("BAMPIAO_MUSE_SITE", "https://muse.ai").rstrip(
                "/"
            ),
            muse_transport=os.environ.get("BAMPIAO_MUSE_TRANSPORT", "hatch").strip().lower(),
            trace_url=os.environ.get(
                "BAMPIAO_TRACE_URL", "https://www.cloudflare.com/cdn-cgi/trace"
            ),
            egress_country=os.environ.get("BAMPIAO_EGRESS_COUNTRY", ""),
            egress_cache_seconds=_env_int("BAMPIAO_EGRESS_CACHE_SECONDS", 60),
            egress_retry_seconds=_env_int("BAMPIAO_EGRESS_RETRY_SECONDS", 600),
            full_retry_seconds=_env_int("BAMPIAO_FULL_RETRY_SECONDS", 6 * 3600),
            max_per_account=_env_int("BAMPIAO_MAX_PER_ACCOUNT", 2),
            max_global=_env_int("BAMPIAO_MAX_GLOBAL", 12),
            max_retrieval_global=_env_int("BAMPIAO_MAX_RETRIEVAL_GLOBAL", 6),
            claim_batch_size=_env_int("BAMPIAO_CLAIM_BATCH_SIZE", 4),
            pool_revision_interval=_env_float("BAMPIAO_POOL_REVISION_INTERVAL", 15.0),
            watchdog_seconds=_env_int("BAMPIAO_WATCHDOG_SECONDS", 300),
            memory_safe_limit=_env_int("BAMPIAO_MEMORY_SAFE_LIMIT", 24),
            memory_limit_bytes=_env_int("BAMPIAO_MEMORY_LIMIT_BYTES", 6 * 1024 * 1024 * 1024),
            memory_pause_expand_bytes=_env_int("BAMPIAO_MEMORY_PAUSE_EXPAND_BYTES", 4831838208),
            memory_stop_generation_bytes=_env_int("BAMPIAO_MEMORY_STOP_GENERATION_BYTES", 5583457484),
            memory_drain_bytes=_env_int("BAMPIAO_MEMORY_DRAIN_BYTES", 6120328396),
            heartbeat_interval=_env_float("BAMPIAO_HEARTBEAT_INTERVAL", 20.0),
            heartbeat_timeout=_env_float("BAMPIAO_HEARTBEAT_TIMEOUT", 10.0),
            lease_seconds=_env_int("BAMPIAO_LEASE_SECONDS", 120),
            pool_interval=_env_float("BAMPIAO_POOL_INTERVAL", 60.0),
            health_probe_interval=_env_float("BAMPIAO_HEALTH_PROBE_INTERVAL", 900.0),
            contract_canary_interval=_env_float(
                "BAMPIAO_CONTRACT_CANARY_INTERVAL", 12 * 3600.0
            ),
            keepalive_interval=_env_float("BAMPIAO_KEEPALIVE_INTERVAL", 600.0),
            relogin_interval=_env_float("BAMPIAO_RELOGIN_INTERVAL", 300.0),
            inbox_scan_interval=_env_float("BAMPIAO_INBOX_SCAN_INTERVAL", 30.0),
            inbox_stale_seconds=_env_int("BAMPIAO_INBOX_STALE_SECONDS", 600),
            archive_ttl_days=_env_int("BAMPIAO_ARCHIVE_TTL_DAYS", 7),
            claim_wait_seconds=_env_int("BAMPIAO_CLAIM_WAIT_SECONDS", 20),
            send_confirm_seconds=_env_float("BAMPIAO_SEND_CONFIRM_SECONDS", 25.0),
            send_giveup_seconds=_env_float("BAMPIAO_SEND_GIVEUP_SECONDS", 60.0),
            send_reclick=os.environ.get("BAMPIAO_SEND_RECLICK", "").strip().lower()
            in ("1", "true", "yes", "on"),
            stop_confirm_seconds=_env_float("BAMPIAO_STOP_CONFIRM_SECONDS", 3.0),
            attachment_settle_seconds=_env_float(
                "BAMPIAO_ATTACHMENT_SETTLE_SECONDS", 3.0
            ),
            attachment_ready_grace_seconds=_env_float(
                "BAMPIAO_ATTACHMENT_READY_GRACE_SECONDS", 8.0
            ),
            input_upload_settle_seconds=_env_float(
                "BAMPIAO_INPUT_UPLOAD_SETTLE_SECONDS", 3.0
            ),
            download_timeout_seconds=_env_float(
                "BAMPIAO_DOWNLOAD_TIMEOUT_SECONDS", 20.0
            ),
            generation_timeout_seconds=_env_float(
                "BAMPIAO_GENERATION_TIMEOUT_SECONDS", 420.0
            ),
            viewer_timeout_seconds=_env_float("BAMPIAO_VIEWER_TIMEOUT_SECONDS", 20.0),
            upload_limit_bytes=_env_int(
                "BAMPIAO_UPLOAD_LIMIT_BYTES", 60 * 1024 * 1024
            ),
            user_bubble_selector=os.environ.get(
                "BAMPIAO_USER_BUBBLE_SELECTOR",
                '[class*="bg-chat-user-bubble"]',
            ),
            agent_bubble_selector=os.environ.get(
                "BAMPIAO_AGENT_BUBBLE_SELECTOR",
                'div[class*="hatch-chat-groupable-bubble"]'
                '[class*="hatch-agent-bubble-bg"]',
            ),
            attachment_selector=os.environ.get(
                "BAMPIAO_ATTACHMENT_SELECTOR",
                '[data-testid="hatch-chat-attachment-presentation-video"]',
            ),
            video_wrapper_selector=os.environ.get(
                "BAMPIAO_VIDEO_WRAPPER_SELECTOR", "[data-hatch-video-wrapper]"
            ),
            browser_channel=os.environ.get("BAMPIAO_BROWSER_CHANNEL", ""),
        )
        if os.environ.get("BAMPIAO_REFETCH_DELAYS"):
            cfg.refetch_delays = tuple(
                float(x)
                for x in os.environ["BAMPIAO_REFETCH_DELAYS"].split(",")
                if x.strip()
            )
        if os.environ.get("BAMPIAO_UPLOAD_RETRY_DELAYS"):
            cfg.upload_retry_delays = tuple(
                float(x)
                for x in os.environ["BAMPIAO_UPLOAD_RETRY_DELAYS"].split(",")
                if x.strip()
            )
        return cfg

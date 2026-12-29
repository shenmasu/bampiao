"""Worker 端到端加密导入信封：独持 RSA-2048 私钥，公钥随心跳上报网关。"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENVELOPE_ALG = "RSA-OAEP-256+A256GCM"
PRIVATE_KEY_NAME = "import_rsa.pem"
PUBLIC_KEY_NAME = "import_rsa.pub"


def ensure_keypair(secrets_dir: Path) -> tuple[Path, str]:
    """确保私钥文件存在（0600），返回 (私钥路径, PEM 公钥文本)。"""
    directory = Path(secrets_dir)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        directory.chmod(0o700)
    except OSError:
        pass
    priv_path = directory / PRIVATE_KEY_NAME
    pub_path = directory / PUBLIC_KEY_NAME
    if priv_path.is_file():
        private_key = serialization.load_pem_private_key(priv_path.read_bytes(), password=None)
    else:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        priv_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        tmp = priv_path.with_suffix(".pem.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, priv_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, priv_path)
    pub_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    try:
        if not pub_path.is_file() or pub_path.read_text(encoding="ascii") != pub_pem:
            pub_path.write_text(pub_pem, encoding="ascii")
    except OSError:
        pass
    return priv_path, pub_pem


def decrypt_envelope(private_pem_path: Path, envelope: dict[str, Any]) -> dict[str, Any]:
    """解密浏览器 WebCrypto 产生的 RSA-OAEP-256 + AES-256-GCM 混合密文信封。"""
    if not isinstance(envelope, dict):
        raise ValueError("加密信封格式无效")
    if envelope.get("v") != 1 or envelope.get("alg") != ENVELOPE_ALG:
        raise ValueError("不支持的加密信封版本或算法")
    try:
        enc_key = base64.b64decode(str(envelope["ek"]), validate=True)
        iv = base64.b64decode(str(envelope["iv"]), validate=True)
        ct = base64.b64decode(str(envelope["ct"]), validate=True)
    except Exception as exc:
        raise ValueError("加密信封 Base64 无效") from exc
    if len(iv) != 12 or len(ct) < 17:
        raise ValueError("加密信封长度无效")
    private_key = serialization.load_pem_private_key(
        Path(private_pem_path).read_bytes(),
        password=None,
    )
    aes_key = private_key.decrypt(
        enc_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    plaintext = AESGCM(aes_key).decrypt(iv, ct, None)
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("解密内容不是 JSON 对象")
    return data

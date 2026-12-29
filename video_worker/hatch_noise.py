"""Noise_XX_25519_AESGCM_SHA256 initiator matching the Muse web bundle.

This is intentionally small and explicit instead of relying on a generic Noise library,
so the state transitions match the captured Muse client.
"""
from __future__ import annotations

import hashlib
import hmac
import os

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

PROTOCOL = b"Noise_XX_25519_AESGCM_SHA256"
EMPTY_AD = b""


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def hkdf_noise(chaining_key: bytes, input_key_material: bytes, outputs: int = 2) -> tuple[bytes, ...]:
    temp = hmac.new(chaining_key, input_key_material, hashlib.sha256).digest()
    out1 = hmac.new(temp, b"\x01", hashlib.sha256).digest()
    out2 = hmac.new(temp, out1 + b"\x02", hashlib.sha256).digest()
    if outputs == 2:
        return out1, out2
    if outputs != 3:
        raise ValueError("Noise HKDF only supports 2 or 3 outputs here")
    out3 = hmac.new(temp, out2 + b"\x03", hashlib.sha256).digest()
    return out1, out2, out3


def nonce12(counter: int) -> bytes:
    if counter < 0 or counter >= 1 << 64:
        raise ValueError("nonce counter out of range")
    # Muse web bundle / wss://hatch.metaaivm.com/v1/noise explicitly encodes
    # the 64-bit Noise nonce counter in big-endian (verified live across 175+ frames).
    return b"\x00" * 4 + counter.to_bytes(8, "big")


class CipherState:
    def __init__(self, key: bytes | None = None) -> None:
        self._key = bytes(key) if key is not None else None
        self._nonce = 0

    @property
    def has_key(self) -> bool:
        return self._key is not None

    @property
    def nonce(self) -> int:
        return self._nonce

    def initialize_key(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("AES-GCM key must be 32 bytes")
        self._key = bytes(key)
        self._nonce = 0

    def encrypt_with_ad(self, ad: bytes, plaintext: bytes) -> bytes:
        if self._key is None:
            return bytes(plaintext)
        nonce = nonce12(self._nonce)
        self._nonce += 1
        return AESGCM(self._key).encrypt(nonce, plaintext, ad)

    def decrypt_with_ad(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self._key is None:
            return bytes(ciphertext)
        nonce = nonce12(self._nonce)
        self._nonce += 1
        return AESGCM(self._key).decrypt(nonce, ciphertext, ad)


class SymmetricState:
    def __init__(self) -> None:
        # Noise InitializeSymmetric(): if the protocol name is shorter than
        # HASHLEN (SHA-256 => 32), pad it with zero bytes.  If it is longer,
        # hash it.  Muse's protocol name is shorter than 32 bytes.
        if len(PROTOCOL) <= 32:
            initial_hash = PROTOCOL.ljust(32, b"\x00")
        else:
            initial_hash = sha256(PROTOCOL)

        self.ck = initial_hash
        self.h = initial_hash
        self.cipher = CipherState()

        # The Muse bundle performs the same explicit empty mixHash step after
        # initialization.
        self.mix_hash(b"")

    def mix_hash(self, data: bytes) -> None:
        self.h = sha256(self.h + data)

    def mix_key(self, ikm: bytes) -> None:
        self.ck, temp_k = hkdf_noise(self.ck, ikm, 2)
        self.cipher = CipherState(temp_k)

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ciphertext = self.cipher.encrypt_with_ad(self.h, plaintext)
        self.mix_hash(ciphertext)
        return ciphertext

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        plaintext = self.cipher.decrypt_with_ad(self.h, ciphertext)
        self.mix_hash(ciphertext)
        return plaintext

    def split(self) -> tuple[CipherState, CipherState]:
        k1, k2 = hkdf_noise(self.ck, b"", 2)
        return CipherState(k1), CipherState(k2)


class NoiseXXInitiator:
    def __init__(self) -> None:
        self.symmetric = SymmetricState()
        self.e_priv: X25519PrivateKey | None = None
        self.s_priv: X25519PrivateKey | None = None
        self.re: bytes | None = None
        self.rs: bytes | None = None
        self.phase = 1

    @staticmethod
    def _pub_bytes(priv: X25519PrivateKey) -> bytes:
        return priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    @staticmethod
    def _dh(priv: X25519PrivateKey, peer_raw: bytes) -> bytes:
        if len(peer_raw) != 32:
            raise ValueError("X25519 public key must be 32 bytes")
        out = priv.exchange(X25519PublicKey.from_public_bytes(peer_raw))
        if out == b"\x00" * 32:
            raise ValueError("X25519 produced all-zero output")
        return out

    def write_message1(self, payload: bytes = b"") -> bytes:
        if self.phase != 1:
            raise RuntimeError("write_message1 in wrong phase")
        self.e_priv = X25519PrivateKey.generate()
        e_pub = self._pub_bytes(self.e_priv)
        self.symmetric.mix_hash(e_pub)
        encrypted_payload = self.symmetric.encrypt_and_hash(payload)
        self.phase = 2
        return e_pub + encrypted_payload

    def read_message2(self, msg: bytes) -> bytes:
        if self.phase != 2:
            raise RuntimeError("read_message2 in wrong phase")
        if len(msg) < 96:
            raise ValueError(f"Noise message2 too short: {len(msg)}")
        assert self.e_priv is not None
        offset = 0
        self.re = msg[offset:offset + 32]
        offset += 32
        self.symmetric.mix_hash(self.re)
        self.symmetric.mix_key(self._dh(self.e_priv, self.re))  # ee
        self.rs = self.symmetric.decrypt_and_hash(msg[offset:offset + 48])
        offset += 48
        self.symmetric.mix_key(self._dh(self.e_priv, self.rs))  # es
        payload = self.symmetric.decrypt_and_hash(msg[offset:])
        self.phase = 3
        return payload

    def write_message3(self, payload: bytes = b"") -> bytes:
        if self.phase != 3:
            raise RuntimeError("write_message3 in wrong phase")
        if self.re is None:
            raise RuntimeError("missing responder ephemeral key")
        self.s_priv = X25519PrivateKey.generate()
        s_pub = self._pub_bytes(self.s_priv)
        encrypted_static = self.symmetric.encrypt_and_hash(s_pub)
        self.symmetric.mix_key(self._dh(self.s_priv, self.re))  # se
        encrypted_payload = self.symmetric.encrypt_and_hash(payload)
        self.phase = 4
        return encrypted_static + encrypted_payload

    def split(self) -> tuple[CipherState, CipherState]:
        if self.phase != 4:
            raise RuntimeError("split in wrong phase")
        self.phase = 5
        return self.symmetric.split()

    @property
    def handshake_hash(self) -> bytes:
        return bytes(self.symmetric.h)

    @property
    def remote_static_public_key(self) -> bytes | None:
        return self.rs


def encode_client_nonce_message1(nonce: bytes) -> bytes:
    # protobuf field 1, bytes: tag 0x0a followed by 32-byte length.
    if len(nonce) != 32:
        raise ValueError("client nonce must be exactly 32 bytes")
    return b"\x0a\x20" + nonce


def make_message1_payload() -> tuple[bytes, bytes]:
    nonce = os.urandom(32)
    return nonce, encode_client_nonce_message1(nonce)


"""Minimal protobuf wire codec for Muse Hatch Noise transport.

The wire shapes below are taken from the browser bundle captured by the user.  Keeping
this codec local avoids a protoc build-time dependency.
"""

from dataclasses import dataclass
import os
import struct
from typing import Iterator

MAX_NOISE_CHUNK_PAYLOAD = 65_489
MAX_NOISE_CHUNKS = 256
MAX_ASSEMBLY_BYTES = 16 * 1024 * 1024


def varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def key(field: int, wire_type: int) -> bytes:
    return varint((field << 3) | wire_type)


def f_varint(field: int, value: int) -> bytes:
    return key(field, 0) + varint(value)


def f_bytes(field: int, value: bytes) -> bytes:
    return key(field, 2) + varint(len(value)) + value


def f_string(field: int, value: str) -> bytes:
    return f_bytes(field, value.encode("utf-8"))


def f_bool(field: int, value: bool) -> bytes:
    return f_varint(field, 1 if value else 0)


def read_varint(data: bytes, pos: int = 0) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated varint")
        b = data[pos]
        pos += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def fields(data: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    pos = 0
    while pos < len(data):
        tag, pos = read_varint(data, pos)
        num, wire_type = tag >> 3, tag & 7
        if wire_type == 0:
            value, pos = read_varint(data, pos)
            yield num, wire_type, value
        elif wire_type == 2:
            length, pos = read_varint(data, pos)
            end = pos + length
            if end > len(data):
                raise ValueError("truncated length-delimited field")
            yield num, wire_type, data[pos:end]
            pos = end
        elif wire_type == 1:
            end = pos + 8
            if end > len(data):
                raise ValueError("truncated fixed64")
            yield num, wire_type, data[pos:end]
            pos = end
        elif wire_type == 5:
            end = pos + 4
            if end > len(data):
                raise ValueError("truncated fixed32")
            yield num, wire_type, data[pos:end]
            pos = end
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")


def signed64(value: int) -> int:
    return value - (1 << 64) if value & (1 << 63) else value


@dataclass(slots=True)
class Header:
    key: str
    value: str

    def encode(self) -> bytes:
        return f_string(1, self.key) + f_string(2, self.value)


@dataclass(slots=True)
class ApplicationRequest:
    verb: str
    path: str
    headers: list[Header]
    body: bytes = b""
    end_body: bool = True

    def encode(self) -> bytes:
        out = bytearray()
        out += f_string(1, self.verb)
        out += f_string(2, self.path)
        for header in self.headers:
            out += f_bytes(3, header.encode())
        if self.body:
            out += f_bytes(4, self.body)
        out += f_bool(5, self.end_body)
        return bytes(out)


@dataclass(slots=True)
class ApplicationResponse:
    status: int = 0
    headers: list[Header] | None = None
    body: bytes = b""
    end_body: bool = False

    @classmethod
    def decode(cls, data: bytes) -> "ApplicationResponse":
        status = 0
        headers: list[Header] = []
        body = b""
        end_body = False
        for num, wire_type, value in fields(data):
            if num == 1 and wire_type == 0:
                status = int(value)
            elif num == 2 and wire_type == 2:
                hkey = hvalue = ""
                for n2, w2, v2 in fields(bytes(value)):
                    if n2 == 1 and w2 == 2:
                        hkey = bytes(v2).decode("utf-8", "replace")
                    elif n2 == 2 and w2 == 2:
                        hvalue = bytes(v2).decode("utf-8", "replace")
                headers.append(Header(hkey, hvalue))
            elif num == 3 and wire_type == 2:
                body = bytes(value)
            elif num == 4 and wire_type == 0:
                end_body = bool(value)
        return cls(status=status, headers=headers, body=body, end_body=end_body)


@dataclass(slots=True)
class DecodedServiceFrame:
    stream_id: int
    kind: str
    payload: object


def encode_service_frame_request(stream_id: int, request: ApplicationRequest) -> bytes:
    return f_varint(1, stream_id) + f_bytes(2, request.encode())


def encode_service_frame_body(stream_id: int, data: bytes, end_body: bool = False) -> bytes:
    chunk = f_bytes(1, data) + f_bool(2, end_body)
    return f_varint(1, stream_id) + f_bytes(4, chunk)


def decode_service_frame(data: bytes) -> DecodedServiceFrame:
    stream_id = 0
    kind = "unknown"
    payload: object = None
    for num, wire_type, value in fields(data):
        if num == 1 and wire_type == 0:
            stream_id = signed64(int(value))
        elif num == 3 and wire_type == 2:
            kind = "response"
            payload = ApplicationResponse.decode(bytes(value))
        elif num == 4 and wire_type == 2:
            chunk_data = b""
            end_body = False
            for n2, w2, v2 in fields(bytes(value)):
                if n2 == 1 and w2 == 2:
                    chunk_data = bytes(v2)
                elif n2 == 2 and w2 == 0:
                    end_body = bool(v2)
            kind = "body_chunk"
            payload = (chunk_data, end_body)
        elif num == 5 and wire_type == 2:
            code = 0
            reason = ""
            for n2, w2, v2 in fields(bytes(value)):
                if n2 == 1 and w2 == 0:
                    code = int(v2)
                elif n2 == 2 and w2 == 2:
                    reason = bytes(v2).decode("utf-8", "replace")
            kind = "reset"
            payload = (code, reason)
    return DecodedServiceFrame(stream_id=stream_id, kind=kind, payload=payload)


SERVICE_DAEMON = 0
SERVICE_SENTINEL = 1
SERVICE_VAULT = 2
SERVICE_AUTHD = 3


def encode_service_request(service: int, service_frame: bytes) -> bytes:
    return f_varint(1, service) + f_bytes(2, service_frame)


def decode_service_response(data: bytes) -> bytes:
    for num, wire_type, value in fields(data):
        if num == 1 and wire_type == 2:
            return bytes(value)
    raise ValueError("ServiceResponse missing payload")


@dataclass(slots=True)
class NoiseChunk:
    chunk_id: int
    chunk_index: int
    total_chunks: int
    payload: bytes

    def encode(self) -> bytes:
        return (
            f_varint(1, self.chunk_id)
            + f_varint(2, self.chunk_index)
            + f_varint(3, self.total_chunks)
            + f_bytes(4, self.payload)
        )

    @classmethod
    def decode(cls, data: bytes) -> "NoiseChunk":
        chunk_id = 0
        chunk_index = 0
        total_chunks = 1
        payload = b""
        for num, wire_type, value in fields(data):
            if num == 1 and wire_type == 0:
                chunk_id = signed64(int(value))
            elif num == 2 and wire_type == 0:
                chunk_index = int(value)
            elif num == 3 and wire_type == 0:
                total_chunks = int(value)
            elif num == 4 and wire_type == 2:
                payload = bytes(value)
        return cls(chunk_id, chunk_index, total_chunks, payload)


def random_int64() -> int:
    return struct.unpack("<q", os.urandom(8))[0]


def split_noise_payload(data: bytes, max_payload: int = MAX_NOISE_CHUNK_PAYLOAD) -> list[bytes]:
    total = max(1, (len(data) + max_payload - 1) // max_payload)
    if total > MAX_NOISE_CHUNKS:
        raise ValueError(f"payload too large for Noise framing: {total} chunks")
    chunk_id = random_int64()
    if not data:
        return [NoiseChunk(chunk_id, 0, 1, b"").encode()]
    return [
        NoiseChunk(
            chunk_id,
            index,
            total,
            data[index * max_payload:(index + 1) * max_payload],
        ).encode()
        for index in range(total)
    ]


class NoiseReassembler:
    def __init__(self) -> None:
        self._pending: dict[int, tuple[int, dict[int, bytes], int]] = {}

    def feed(self, raw: bytes) -> bytes | None:
        chunk = NoiseChunk.decode(raw)
        if chunk.total_chunks < 1 or chunk.total_chunks > MAX_NOISE_CHUNKS:
            raise ValueError("invalid total_chunks")
        if chunk.chunk_index < 0 or chunk.chunk_index >= chunk.total_chunks:
            raise ValueError("invalid chunk_index")
        if len(chunk.payload) > MAX_NOISE_CHUNK_PAYLOAD:
            raise ValueError("noise frame payload too large")
        total, parts, size = self._pending.get(
            chunk.chunk_id, (chunk.total_chunks, {}, 0)
        )
        if total != chunk.total_chunks:
            self._pending.pop(chunk.chunk_id, None)
            raise ValueError("inconsistent total_chunks")
        if chunk.chunk_index in parts:
            self._pending.pop(chunk.chunk_id, None)
            raise ValueError("duplicate noise chunk")
        parts[chunk.chunk_index] = chunk.payload
        size += len(chunk.payload)
        if size > MAX_ASSEMBLY_BYTES:
            self._pending.pop(chunk.chunk_id, None)
            raise ValueError("noise assembly exceeded 16 MiB")
        self._pending[chunk.chunk_id] = (total, parts, size)
        if len(parts) != total:
            return None
        self._pending.pop(chunk.chunk_id, None)
        return b"".join(parts[index] for index in range(total))

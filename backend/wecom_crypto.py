"""Zero-dependency Enterprise WeChat (WeCom) callback crypto helper.

Implements SHA1 signature verification and AES-256-CBC (PKCS#7 32-byte block)
message decryption per the official WeCom callback specification. Uses
`cryptography` if available and falls back to a self-contained pure-Python
FIPS-197 AES-256 implementation so Alpine containers require no C build deps.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import xml.etree.ElementTree as ET
from typing import Dict

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception:
    Cipher = None
    algorithms = None
    modes = None


# FIPS-197 AES S-box & inverse S-box
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


def _expand_key_256(key: bytes) -> list[list[int]]:
    if len(key) != 32:
        raise ValueError("AES-256 key must be 32 bytes")
    w: list[list[int]] = [list(key[i : i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        temp = list(w[i - 1])
        if i % 8 == 0:
            temp = [_SBOX[b] for b in (temp[1], temp[2], temp[3], temp[0])]
            temp[0] ^= _RCON[i // 8]
        elif i % 8 == 4:
            temp = [_SBOX[b] for b in temp]
        w.append([w[i - 8][j] ^ temp[j] for j in range(4)])
    # Group into 15 round keys of 16 bytes each
    round_keys: list[list[int]] = []
    for r in range(15):
        rk: list[int] = []
        for col in range(4):
            rk.extend(w[r * 4 + col])
        round_keys.append(rk)
    return round_keys


def _aes256_decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[14][i] for i in range(16)]
    for rnd in range(13, 0, -1):
        # InvShiftRows
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        # InvSubBytes
        s = [_INV_SBOX[b] for b in s]
        # AddRoundKey
        rk = round_keys[rnd]
        s = [s[i] ^ rk[i] for i in range(16)]
        # InvMixColumns
        ns = [0] * 16
        for c in range(4):
            o = c * 4
            a0, a1, a2, a3 = s[o], s[o + 1], s[o + 2], s[o + 3]
            ns[o] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
            ns[o + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
            ns[o + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
            ns[o + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
        s = ns

    # Final round (no InvMixColumns)
    s = [
        s[0], s[13], s[10], s[7],
        s[4], s[1], s[14], s[11],
        s[8], s[5], s[2], s[15],
        s[12], s[9], s[6], s[3],
    ]
    s = [_INV_SBOX[b] for b in s]
    rk0 = round_keys[0]
    return bytes(s[i] ^ rk0[i] for i in range(16))


def _aes256_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    if len(ciphertext) == 0 or len(ciphertext) % 16 != 0:
        raise ValueError("Invalid AES-CBC ciphertext length")
    if Cipher is not None and algorithms is not None and modes is not None:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return decryptor.update(ciphertext) + decryptor.finalize()
    round_keys = _expand_key_256(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(ciphertext), 16):
        block = ciphertext[offset : offset + 16]
        dec = _aes256_decrypt_block(block, round_keys)
        out.extend(dec[i] ^ prev[i] for i in range(16))
        prev = block
    return bytes(out)


def _decode_aes_key(encoding_aes_key: str) -> bytes:
    raw = str(encoding_aes_key or "").strip()
    if len(raw) != 43:
        raise ValueError("EncodingAESKey 长度必须为 43 位")
    key = base64.b64decode(raw + "=")
    if len(key) != 32:
        raise ValueError("EncodingAESKey 解码后长度无效")
    return key


def compute_signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    items = sorted([str(token), str(timestamp), str(nonce), str(encrypt)])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


def _decrypt_wecom_payload(encoding_aes_key: str, corpid: str, encrypted_b64: str) -> bytes:
    key = _decode_aes_key(encoding_aes_key)
    iv = key[:16]
    ciphertext = base64.b64decode(encrypted_b64)
    plain = _aes256_cbc_decrypt(key, iv, ciphertext)
    pad = plain[-1]
    if pad < 1 or pad > 32 or plain[-pad:] != bytes([pad]) * pad:
        raise ValueError("PKCS7 填充校验失败")
    content = plain[:-pad]
    if len(content) < 20:
        raise ValueError("解密内容过短")
    msg_len = struct.unpack("!I", content[16:20])[0]
    msg_bytes = content[20 : 20 + msg_len]
    recv_corpid = content[20 + msg_len :].decode("utf-8", errors="strict")
    if corpid and recv_corpid != corpid:
        raise ValueError("CorpID 不匹配")
    return msg_bytes


def verify_url(
    token: str,
    encoding_aes_key: str,
    corpid: str,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    echostr: str,
) -> str:
    candidate = str(echostr or "")
    expected = compute_signature(token, timestamp, nonce, candidate)
    if not hmac.compare_digest(expected, str(msg_signature or "")):
        # Some reverse proxies convert '+' in query params into spaces
        if " " in candidate:
            fixed = candidate.replace(" ", "+")
            if hmac.compare_digest(compute_signature(token, timestamp, nonce, fixed), str(msg_signature or "")):
                candidate = fixed
            else:
                raise ValueError("签名校验失败")
        else:
            raise ValueError("签名校验失败")
    return _decrypt_wecom_payload(encoding_aes_key, corpid, candidate).decode("utf-8")


def decrypt_message(
    token: str,
    encoding_aes_key: str,
    corpid: str,
    msg_signature: str,
    timestamp: str,
    nonce: str,
    xml_bytes: bytes,
) -> Dict[str, str]:
    root = ET.fromstring(xml_bytes)
    encrypt_node = root.find("Encrypt")
    if encrypt_node is None or not (encrypt_node.text or "").strip():
        raise ValueError("回调 XML 缺少 Encrypt 字段")
    encrypted = encrypt_node.text.strip()
    expected = compute_signature(token, timestamp, nonce, encrypted)
    if not hmac.compare_digest(expected, str(msg_signature or "")):
        raise ValueError("签名校验失败")
    plain_xml = _decrypt_wecom_payload(encoding_aes_key, corpid, encrypted)
    msg_root = ET.fromstring(plain_xml)
    result: Dict[str, str] = {}
    for child in msg_root:
        result[child.tag] = (child.text or "").strip()
    return result

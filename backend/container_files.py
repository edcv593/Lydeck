"""Guarded container file browser, read-only preview, download, and controlled upload."""
import io
import json
import posixpath
import re
import stat
import tarfile
from pathlib import PurePosixPath

import docker

MAX_LIST_ENTRIES = 500
MAX_PREVIEW_BYTES = 512 * 1024
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

VIRTUAL_BLOCKED = ("/proc", "/sys", "/dev")
UPLOAD_BLOCKED_PREFIXES = (
    "/proc", "/sys", "/dev", "/bin", "/sbin",
    "/usr/bin", "/usr/sbin", "/lib", "/lib64", "/boot",
)
UPLOAD_BLOCKED_FILES = (
    "/etc/shadow", "/etc/gshadow", "/etc/passwd", "/etc/group", "/etc/sudoers",
)
UPLOAD_BLOCKED_DIRS = ("/etc/sudoers.d",)
READ_BLOCKED_FILES = ("/etc/shadow", "/etc/gshadow")

SENSITIVE_NAME_RE = re.compile(
    r"(?:^\.env(?:\.[^/]+)?$|\.(?:pem|key|p12|pfx)$|id_(?:rsa|ed25519|ecdsa|dsa)$|secret|credential|password)",
    re.I,
)
SENSITIVE_LINE_RE = re.compile(
    r"(?im)^(\s*(?:export\s+)?[A-Za-z0-9_.-]*(?:PASS|PASSWORD|PWD|SECRET|TOKEN|API_KEY|PRIVATE_KEY|ACCESS_KEY|AUTH|COOKIE|DSN|CREDENTIAL)[A-Za-z0-9_.-]*\s*[:=]\s*)([^\r\n]+)$"
)
PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
MASK_SENTINEL = "••••••"

# Runs inside the target container via positional argv ($1=path, $2=limit).
# Never uses eval or interpolates untrusted strings into shell syntax.
_LIST_SH = r'''
set -u
DIR="$1"
LIMIT="$2"
if [ -L "$DIR" ] && [ "$DIR" != "/" ]; then
  echo "__LYDECK_ERR__:SYMLINK"
  exit 0
fi
if [ ! -d "$DIR" ]; then
  echo "__LYDECK_ERR__:NOT_DIR"
  exit 0
fi
PY=""
if command -v python3 >/dev/null 2>&1; then
  PY="python3"
elif command -v python >/dev/null 2>&1; then
  PY="python"
fi
if [ -n "$PY" ]; then
  "$PY" -I -c '
import json, os, stat, sys, time
target = sys.argv[1]
limit = max(1, min(1000, int(sys.argv[2])))
entries = []
truncated = False
try:
    with os.scandir(target) as it:
        for item in it:
            if len(entries) >= limit:
                truncated = True
                break
            try:
                st = os.lstat(item.path)
            except OSError:
                continue
            mode = st.st_mode
            if stat.S_ISDIR(mode):
                kind = "dir"
            elif stat.S_ISLNK(mode):
                kind = "symlink"
            elif stat.S_ISREG(mode):
                kind = "file"
            else:
                kind = "other"
            link_target = ""
            if kind == "symlink":
                try:
                    link_target = os.readlink(item.path)[:256]
                except OSError:
                    link_target = ""
            entries.append({
                "name": item.name,
                "type": kind,
                "size": int(st.st_size),
                "mode": stat.filemode(mode),
                "mtime": time.strftime("%Y-%m-%d %H:%M", time.gmtime(st.st_mtime)),
                "owner": f"{st.st_uid}:{st.st_gid}",
                "link_target": link_target,
            })
    print("__LYDECK_JSON__:" + json.dumps({"entries": entries, "truncated": truncated}))
except PermissionError:
    print("__LYDECK_ERR__:PERMISSION")
except FileNotFoundError:
    print("__LYDECK_ERR__:NOT_FOUND")
except OSError as exc:
    print("__LYDECK_ERR__:OS_ERROR:" + str(exc.errno or ""))
' "$DIR" "$LIMIT"
  exit 0
fi
if ls -lan -- "$DIR" >/dev/null 2>&1; then
  echo "__LYDECK_LS__"
  ls -lan -- "$DIR" 2>/dev/null | head -n $((LIMIT + 2))
elif ls -la -- "$DIR" >/dev/null 2>&1; then
  echo "__LYDECK_LS__"
  ls -la -- "$DIR" 2>/dev/null | head -n $((LIMIT + 2))
else
  echo "__LYDECK_ERR__:PERMISSION"
fi
'''

_GUARD_SH = r'''
set -u
TARGET="$1"
MODE="$2"
if [ -L "$TARGET" ] && [ "$TARGET" != "/" ]; then
  echo "__LYDECK_GUARD__:SYMLINK"
  exit 0
fi
if [ "$MODE" = "upload_dir" ] && [ ! -d "$TARGET" ]; then
  echo "__LYDECK_GUARD__:NOT_DIR"
  exit 0
fi
if command -v readlink >/dev/null 2>&1; then
  REAL="$(readlink -f -- "$TARGET" 2>/dev/null || true)"
  if [ -n "$REAL" ]; then
    echo "__LYDECK_REAL__:$REAL"
  fi
fi
echo "__LYDECK_GUARD__:OK"
'''


def _is_under(path, prefixes):
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def normalize_container_path(raw_path):
    """Strictly validate and normalize an absolute POSIX container path."""
    text = str(raw_path if raw_path is not None else "/").strip()
    if not text:
        text = "/"
    if len(text) > 1024:
        raise ValueError("路径长度不能超过 1024 个字符")
    if any(ch in text for ch in ("\x00", "\r", "\n", "\\")) or not text.isprintable():
        raise ValueError("路径包含非法字符")
    if not text.startswith("/") or text.startswith("//"):
        raise ValueError("容器路径必须为以 / 开头的绝对路径")
    raw_parts = text.split("/")
    if any(part == ".." for part in raw_parts):
        raise ValueError("路径禁止包含 .. 上级跳转")
    normalized = posixpath.normpath(text)
    if not normalized.startswith("/"):
        raise ValueError("无效的容器路径")
    return normalized


def validate_filename(raw_name):
    """Validate a single-segment filename safe for container upload."""
    name = str(raw_name or "").strip()
    if not name or len(name) > 255:
        raise ValueError("文件名长度无效（1–255 个字符）")
    if name in (".", ".."):
        raise ValueError("文件名不能为 . 或 ..")
    if "/" in name or "\\" in name or any(ch in name for ch in ("\x00", "\r", "\n")):
        raise ValueError("文件名不能包含斜杠或控制字符")
    if not name.isprintable():
        raise ValueError("文件名包含不可打印字符")
    return name


def check_read_allowed(path):
    """Block virtual kernel filesystems and critical shadow credential files."""
    if _is_under(path, VIRTUAL_BLOCKED):
        raise PermissionError("禁止访问虚拟系统目录（/proc、/sys、/dev）")
    if path in READ_BLOCKED_FILES:
        raise PermissionError("禁止读取系统凭据文件")


def check_upload_allowed(target_dir, filename):
    """Block uploading into virtual, binary, boot, or sensitive auth paths."""
    if _is_under(target_dir, VIRTUAL_BLOCKED):
        raise PermissionError("禁止向虚拟系统目录（/proc、/sys、/dev）上传文件")
    if _is_under(target_dir, UPLOAD_BLOCKED_PREFIXES) or _is_under(target_dir, UPLOAD_BLOCKED_DIRS):
        raise PermissionError("禁止向系统核心二进制或提权配置目录上传文件")
    full_path = posixpath.join(target_dir, filename)
    if full_path in UPLOAD_BLOCKED_FILES or _is_under(full_path, UPLOAD_BLOCKED_PREFIXES) or _is_under(full_path, UPLOAD_BLOCKED_DIRS):
        raise PermissionError("禁止覆盖关键系统文件")
    return full_path


def _redact_preview_text(path, text):
    """Mask private keys and sensitive KEY=VALUE assignments during read-only preview."""
    masked = False

    def _mask_key(match):
        nonlocal masked
        masked = True
        return "-----BEGIN PRIVATE KEY-----\n" + MASK_SENTINEL + "\n-----END PRIVATE KEY-----"

    out = PRIVATE_KEY_BLOCK_RE.sub(_mask_key, text)

    def _mask_kv(match):
        nonlocal masked
        val = match.group(2).strip()
        if not val or val == MASK_SENTINEL:
            return match.group(0)
        masked = True
        return match.group(1) + MASK_SENTINEL

    out = SENSITIVE_LINE_RE.sub(_mask_kv, out)
    is_sensitive_name = bool(SENSITIVE_NAME_RE.search(PurePosixPath(path).name))
    return out, masked, is_sensitive_name


def _decode_archive_stat(stat_info):
    """Decode Docker X-Docker-Container-Path-Stat supporting Go os.FileMode and POSIX modes."""
    info = stat_info if isinstance(stat_info, dict) else {}
    raw_mode = info.get("mode")
    try:
        mode = int(raw_mode or 0)
    except (TypeError, ValueError):
        mode = 0
    try:
        size = max(0, int(info.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    link_target = str(info.get("linkTarget") or "").strip()

    if mode >= 0x100000:
        # Go io/fs FileMode bits from Docker Engine API.
        is_dir = bool(mode & (1 << 31))
        is_symlink = bool(mode & (1 << 27)) or bool(link_target)
        is_special = bool(mode & ((1 << 26) | (1 << 25) | (1 << 24) | (1 << 21)))
    else:
        fmt = stat.S_IFMT(mode)
        is_dir = fmt == stat.S_IFDIR
        is_symlink = fmt == stat.S_IFLNK or bool(link_target)
        is_special = fmt in (stat.S_IFIFO, stat.S_IFBLK, stat.S_IFCHR, stat.S_IFSOCK)

    return {
        "name": str(info.get("name") or ""),
        "size": size,
        "mtime": str(info.get("mtime") or ""),
        "is_dir": is_dir,
        "is_symlink": is_symlink,
        "is_special": is_special,
        "link_target": link_target,
    }


def _read_bounded_tar(chunks, max_bytes):
    """Extract strictly one regular file from a Docker get_archive tar stream."""
    buf = bytearray()
    cap = max_bytes + 65536
    for chunk in chunks:
        if not chunk:
            continue
        remaining = cap - len(buf)
        if remaining <= 0:
            raise ValueError("归档数据超出单文件大小上限")
        buf.extend(chunk[:remaining])
        if len(buf) >= cap:
            raise ValueError("归档数据超出单文件大小上限")
    try:
        tf = tarfile.open(fileobj=io.BytesIO(bytes(buf)), mode="r:*")
    except (tarfile.TarError, OSError) as exc:
        raise ValueError("无法解析容器返回的文件归档") from exc
    with tf:
        members = tf.getmembers()
        if len(members) != 1:
            raise ValueError("仅支持读取单个普通文件，不支持目录或多文件归档")
        member = members[0]
        if member.issym() or member.islnk():
            raise PermissionError("拒绝读取或跟随符号链接/硬链接文件")
        if member.isdir():
            raise ValueError("目标路径为目录，请使用目录浏览")
        if not member.isreg():
            raise PermissionError("仅允许访问普通文件，拒绝设备或管道文件")
        if ".." in PurePosixPath(member.name).parts or member.name.startswith("/"):
            raise ValueError("归档成员路径不安全，已拒绝")
        if member.size > max_bytes:
            raise ValueError(f"文件超出大小限制（最大 {max_bytes // 1024} KiB）")
        extracted = tf.extractfile(member)
        if extracted is None:
            raise ValueError("无法提取文件内容")
        data = extracted.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("文件内容超出大小限制")
        return member.name, data


def _build_single_file_tar(filename, content_bytes):
    """Build a deterministic in-memory POSIX tar containing exactly one regular file."""
    validate_filename(filename)
    if len(content_bytes) > MAX_UPLOAD_BYTES:
        raise ValueError(f"上传文件超出限制（最大 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB）")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo(name=filename)
        info.size = len(content_bytes)
        info.mode = 0o644
        info.type = tarfile.REGTYPE
        info.uid = 0
        info.gid = 0
        tf.addfile(info, io.BytesIO(content_bytes))
    return buf.getvalue()


def _parse_ls_output(text, limit=MAX_LIST_ENTRIES):
    """Parse POSIX `ls -lan` output safely without shell evaluation."""
    entries = []
    truncated = False
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip("\r")
        if not line or line.startswith("total "):
            continue
        parts = line.split(None, 8)
        if len(parts) < 9:
            continue
        mode, _links, uid, gid, size_str, mon, day, time_or_year, rest = parts
        link_target = ""
        name = rest
        if mode.startswith("l") and " -> " in rest:
            name, link_target = rest.split(" -> ", 1)
        if name in (".", "..") or not name:
            continue
        if len(entries) >= limit:
            truncated = True
            break
        kind = "dir" if mode.startswith("d") else "symlink" if mode.startswith("l") else "file" if mode.startswith("-") else "other"
        try:
            size = int(size_str)
        except ValueError:
            size = 0
        entries.append({
            "name": name,
            "type": kind,
            "size": size,
            "mode": mode,
            "mtime": f"{mon} {day} {time_or_year}",
            "owner": f"{uid}:{gid}",
            "link_target": link_target[:256],
        })
    return entries, truncated


def _sort_entries(entries):
    rank = {"dir": 0, "symlink": 1, "file": 2, "other": 3}
    return sorted(entries, key=lambda e: (rank.get(e.get("type"), 9), str(e.get("name") or "").casefold()))


def _decode_exec_output(result):
    raw_out = getattr(result, "output", b"")
    if isinstance(raw_out, tuple):
        raw_out = raw_out[0] or b""
    return raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, (bytes, bytearray)) else str(raw_out or "")


def _check_symlink_guard(container, target_path, mode="read", is_upload=False):
    """For running containers, reject direct symlinks and symlinks resolving into blocked paths."""
    if getattr(container, "status", "") != "running":
        return
    try:
        res = container.exec_run(["/bin/sh", "-c", _GUARD_SH, "_", target_path, mode], demux=True)
    except (docker.errors.DockerException, OSError):
        return
    out = _decode_exec_output(res)
    for line in out.splitlines():
        if line == "__LYDECK_GUARD__:SYMLINK":
            raise PermissionError("拒绝访问或写入符号链接目标")
        if line == "__LYDECK_GUARD__:NOT_DIR":
            raise ValueError("目标上传目录不存在或不是普通目录")
        if line.startswith("__LYDECK_REAL__:"):
            real = line.split(":", 1)[1].strip()
            if real.startswith("/"):
                norm_real = posixpath.normpath(real)
                if is_upload:
                    if (_is_under(norm_real, UPLOAD_BLOCKED_PREFIXES)
                            or _is_under(norm_real, UPLOAD_BLOCKED_DIRS)
                            or norm_real in UPLOAD_BLOCKED_FILES):
                        raise PermissionError("目标真实路径指向受保护系统目录，已拒绝上传")
                else:
                    if _is_under(norm_real, VIRTUAL_BLOCKED) or norm_real in READ_BLOCKED_FILES:
                        raise PermissionError("目标真实路径指向受保护路径，已拒绝访问")


def _assert_not_protected(attrs):
    import container_ops
    if container_ops.is_protected(attrs):
        raise PermissionError("面板自身容器受保护，禁止文件浏览或读写")


def _is_readonly_rootfs(attrs):
    return bool(((attrs.get("HostConfig") or {}).get("ReadonlyRootfs")))


def list_directory(client, cid, raw_path="/"):
    """Safely list entries in one container directory without following symlinks."""
    path = normalize_container_path(raw_path)
    check_read_allowed(path)
    container = client.containers.get(cid)
    attrs = container.attrs or {}
    _assert_not_protected(attrs)
    readonly_rootfs = _is_readonly_rootfs(attrs)
    running = (attrs.get("State") or {}).get("Status") == "running" or getattr(container, "status", "") == "running"
    parent = "" if path == "/" else (posixpath.dirname(path) or "/")
    can_upload = (
        not readonly_rootfs
        and not _is_under(path, UPLOAD_BLOCKED_PREFIXES)
        and not _is_under(path, UPLOAD_BLOCKED_DIRS)
    )

    if not running:
        return {
            "ok": True,
            "path": path,
            "parent": parent,
            "running": False,
            "readonly_rootfs": readonly_rootfs,
            "can_upload": can_upload,
            "entries": [],
            "truncated": False,
            "message": "容器当前未运行，暂不支持列出目录；可直接输入已知绝对路径预览或下载单个文件。",
        }

    res = container.exec_run(
        ["/bin/sh", "-c", _LIST_SH, "_", path, str(MAX_LIST_ENTRIES)],
        demux=True,
    )
    out = _decode_exec_output(res)
    if "__LYDECK_ERR__:SYMLINK" in out:
        raise PermissionError("拒绝进入符号链接目录")
    if "__LYDECK_ERR__:NOT_DIR" in out:
        raise ValueError("目标路径不是目录")
    if "__LYDECK_ERR__:NOT_FOUND" in out:
        raise FileNotFoundError("目录不存在")
    if "__LYDECK_ERR__:PERMISSION" in out:
        raise PermissionError("无权读取该目录")

    entries = []
    truncated = False
    if "__LYDECK_JSON__:" in out:
        payload_str = out.split("__LYDECK_JSON__:", 1)[1].strip().splitlines()[0]
        try:
            payload = json.loads(payload_str)
            entries = payload.get("entries") or []
            truncated = bool(payload.get("truncated"))
        except ValueError:
            raise OSError("解析容器目录列表失败")
    elif "__LYDECK_LS__" in out:
        ls_body = out.split("__LYDECK_LS__", 1)[1]
        entries, truncated = _parse_ls_output(ls_body, MAX_LIST_ENTRIES)
    else:
        raise OSError("容器内缺少 /bin/sh 或 ls，无法列出目录（仍可直接预览/下载已知路径）")

    # Normalize paths cleanly and hide virtual links if browsed from "/"
    enriched = []
    for item in entries:
        name = str(item.get("name") or "")
        if not name or name in (".", ".."):
            continue
        full = posixpath.join(path, name)
        blocked = _is_under(full, VIRTUAL_BLOCKED) or full in READ_BLOCKED_FILES
        enriched.append({
            "name": name,
            "path": full,
            "type": str(item.get("type") or "other"),
            "size": int(item.get("size") or 0),
            "mode": str(item.get("mode") or ""),
            "mtime": str(item.get("mtime") or ""),
            "owner": str(item.get("owner") or ""),
            "link_target": str(item.get("link_target") or ""),
            "blocked": blocked,
        })
    return {
        "ok": True,
        "path": path,
        "parent": parent,
        "running": True,
        "readonly_rootfs": readonly_rootfs,
        "can_upload": can_upload,
        "entries": _sort_entries(enriched),
        "truncated": truncated,
        "message": "",
    }


def _fetch_single_file(client, cid, raw_path, max_bytes):
    path = normalize_container_path(raw_path)
    check_read_allowed(path)
    container = client.containers.get(cid)
    attrs = container.attrs or {}
    _assert_not_protected(attrs)
    _check_symlink_guard(container, path, mode="read", is_upload=False)

    chunks, stat_info = container.get_archive(path)
    meta = _decode_archive_stat(stat_info)
    if meta["is_symlink"]:
        raise PermissionError("拒绝访问符号链接文件")
    if meta["is_dir"]:
        raise ValueError("目标路径是目录，不能按文件读取")
    if meta["is_special"]:
        raise PermissionError("仅支持读取普通文件")
    if meta["size"] > max_bytes:
        limit_label = f"{max_bytes // (1024 * 1024)} MiB" if max_bytes >= 1024 * 1024 else f"{max_bytes // 1024} KiB"
        raise ValueError(f"文件体积超出限制（最大 {limit_label}）")

    _member_name, data = _read_bounded_tar(chunks, max_bytes)
    filename = PurePosixPath(path).name or meta["name"] or "file"
    safe_dl_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", filename).strip("._") or "file"
    return path, filename, safe_dl_name, data, meta


def preview_file(client, cid, raw_path):
    """Read-only preview of a single regular file (max 512 KiB) with secret redaction."""
    path, filename, _safe_name, data, meta = _fetch_single_file(client, cid, raw_path, MAX_PREVIEW_BYTES)
    sample = data[:8192]
    is_binary = b"\x00" in sample
    if not is_binary and sample:
        try:
            sample.decode("utf-8")
        except UnicodeDecodeError:
            bad = sum(1 for b in sample if b < 9 or (13 < b < 32))
            if bad > max(4, len(sample) // 20):
                is_binary = True
    if is_binary:
        return {
            "ok": True,
            "path": path,
            "name": filename,
            "size": len(data),
            "mtime": meta["mtime"],
            "binary": True,
            "masked": False,
            "sensitive_file": bool(SENSITIVE_NAME_RE.search(filename)),
            "content": "",
            "message": "检测到二进制文件，暂不支持文本预览，请直接下载查看。",
        }
    text = data.decode("utf-8", errors="replace")
    redacted, masked, sensitive_file = _redact_preview_text(path, text)
    return {
        "ok": True,
        "path": path,
        "name": filename,
        "size": len(data),
        "mtime": meta["mtime"],
        "binary": False,
        "masked": masked,
        "sensitive_file": sensitive_file,
        "content": redacted,
        "message": "已自动脱敏隐藏疑似密钥/密码字段（仅预览脱敏，下载前请确认安全）" if masked else "",
    }


def download_file(client, cid, raw_path):
    """Safely fetch a single regular file (max 20 MiB) for attachment download."""
    path, _filename, safe_dl_name, data, _meta = _fetch_single_file(client, cid, raw_path, MAX_DOWNLOAD_BYTES)
    return path, safe_dl_name, data


def upload_file(client, cid, raw_dir, raw_filename, content_bytes):
    """Safely upload a single regular file into a container directory via put_archive."""
    target_dir = normalize_container_path(raw_dir)
    filename = validate_filename(raw_filename)
    full_path = check_upload_allowed(target_dir, filename)
    if not isinstance(content_bytes, (bytes, bytearray)):
        raise ValueError("无效的上传文件内容")
    data = bytes(content_bytes)
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"上传文件不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")

    container = client.containers.get(cid)
    attrs = container.attrs or {}
    _assert_not_protected(attrs)
    if _is_readonly_rootfs(attrs):
        raise PermissionError("容器根文件系统为只读，无法上传文件")

    _check_symlink_guard(container, target_dir, mode="upload_dir", is_upload=True)
    _check_symlink_guard(container, full_path, mode="upload_file", is_upload=True)

    tar_bytes = _build_single_file_tar(filename, data)
    ok = container.put_archive(target_dir, tar_bytes)
    if ok is False:
        raise RuntimeError("Docker 拒绝写入目标目录，请确认目录存在且可写")
    return {
        "ok": True,
        "dir": target_dir,
        "name": filename,
        "path": full_path,
        "size": len(data),
        "message": f"已上传 {filename} 至 {target_dir}（{len(data)} 字节）",
    }

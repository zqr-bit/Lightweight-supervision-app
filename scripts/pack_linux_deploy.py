#!/usr/bin/env python3
"""把经营督办打成可上传一次、执行一次的自解包部署脚本。"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import tarfile
from pathlib import Path

MARKER = "DUBAN_PAYLOAD_V1_BEGIN"
VERSION = "1.0.0"
WHITELIST = ("app", "samples", "requirements.txt")
SKIP_NAMES = {".env", ".venv", "data", "__pycache__", ".pytest_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm"}


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def should_skip(path: Path) -> bool:
    if path.name in SKIP_NAMES or path.suffix in SKIP_SUFFIXES:
        return True
    return any(part in SKIP_NAMES for part in path.parts)


def add_whitelist(tar: tarfile.TarFile, root: Path) -> list[str]:
    names: list[str] = []
    for item in WHITELIST:
        src = root / item
        if not src.exists():
            raise SystemExit(f"缺少打包内容: {src}")
        if src.is_file():
            tar.add(src, arcname=item, recursive=False)
            names.append(item)
            continue
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = [d for d in dirnames if d not in SKIP_NAMES]
            current = Path(dirpath)
            for filename in filenames:
                full = current / filename
                rel = full.relative_to(root).as_posix()
                if should_skip(full) or full.is_symlink():
                    continue
                tar.add(full, arcname=rel, recursive=False)
                names.append(rel)
    return names


def build_payload(root: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        add_whitelist(tar, root)
        version_bytes = (VERSION + "\n").encode("utf-8")
        info = tarfile.TarInfo(name="VERSION")
        info.size = len(version_bytes)
        tar.addfile(info, io.BytesIO(version_bytes))
    return buffer.getvalue()


def lf_bytes(text: str) -> bytes:
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def pack(header_path: Path, output_path: Path) -> str:
    root = repo_root()
    header = header_path.read_text(encoding="utf-8")
    if any(line.strip() == MARKER for line in header.splitlines()):
        raise SystemExit("脚本头不能包含完整载荷标记行")
    if MARKER in header:
        raise SystemExit("脚本头不能出现完整载荷标记文本")
    payload = build_payload(root)
    digest = hashlib.sha256(payload).hexdigest()
    header = header.replace("@PAYLOAD_SHA256@", digest).replace("@DEPLOY_VERSION@", VERSION)
    if not header.endswith("\n"):
        header += "\n"
    if not header.rstrip().endswith("exit $?"):
        header += "exit $?\n"
    if "PAYLOAD_SHA256=" not in header:
        raise SystemExit("脚本头缺少 PAYLOAD_SHA256 占位")
    encoded = __import__("base64").encodebytes(payload).decode("ascii")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    blob = lf_bytes(header) + lf_bytes(MARKER + "\n") + lf_bytes(encoded)
    output_path.write_bytes(blob)
    os.chmod(output_path, 0o755)
    file_digest = hashlib.sha256(blob).hexdigest()
    print(f"packed: {output_path}")
    print(f"version: {VERSION}")
    print(f"payload_sha256: {digest}")
    print(f"file_sha256: {file_digest}")
    return file_digest


def main() -> int:
    parser = argparse.ArgumentParser(description="打包经营督办 Linux 自解部署脚本")
    parser.add_argument(
        "--header",
        default=str(Path(__file__).with_name("linux-migrate.sh")),
        help="部署脚本头",
    )
    parser.add_argument(
        "--output",
        default=str(Path(__file__).with_name(f"duban-deploy-v{VERSION}.sh")),
        help="输出的自解包脚本",
    )
    args = parser.parse_args()
    pack(Path(args.header), Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

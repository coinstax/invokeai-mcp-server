"""Temporary download links for finished videos.

A file is copied into ``<INVOKEAI_SHARE_DIR>/<random code>/`` and a web server
publishes that directory under ``INVOKEAI_SHARE_URL``. Anyone who has the link can
download the file, so the code is unguessable and the file is removed after
``INVOKEAI_SHARE_TTL_HOURS``.

The web server reads the files as another user: keep the other users of the host out
with the permissions of INVOKEAI_SHARE_DIR itself (no listing, traversal for the web
server only), and forbid directory listings.
"""

import hashlib
import json
import logging
import re
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Optional
from urllib.parse import quote

logger = logging.getLogger("invokeai-mcp")

DEFAULT_TTL_HOURS = 24.0
DEFAULT_MAX_BYTES = 512 * 1024 * 1024
DEFAULT_TOTAL_BYTES = 2 * 1024 * 1024 * 1024  # all shares of all users together
# token_urlsafe(32); cleanup never touches anything that does not look like ours
_CODE = re.compile(r"[A-Za-z0-9_-]{43}")
# videos only: whoever chooses the InvokeAI URL must not get to publish other files
_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,200}\.mp4")


# Sharing is the operator's decision. It is read from this file only, never from the
# environment: whoever can set the server's variables must not be able to switch it on.
CONFIG_FILE = Path("/etc/mcp-server-invokeai/share.json")


def from_config(path: Path, base_url: str, owner: str) -> "ShareStore":
    """The store described by the operator's file, disabled unless it lists this InvokeAI."""
    try:
        config = json.loads(path.read_text())
        allowed = {str(url).rstrip("/") for url in config["invokeai_urls"]}
        if base_url.rstrip("/") in allowed:
            return ShareStore(str(config["directory"]), str(config["url"]), str(config.get("ttl_hours", "")),
                              str(config.get("max_bytes", "")), owner=owner)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("Ignoring the download link configuration: %s", type(exc).__name__)
    return ShareStore("", "")


class ShareStore:
    def __init__(self, directory: str, url: str, ttl_hours: str = "", max_bytes: str = "", owner: str = "",
                 total_bytes: int = DEFAULT_TOTAL_BYTES):
        self.directory = Path(directory) if directory else None
        self.url = url.rstrip("/")
        self.ttl = _positive(ttl_hours, DEFAULT_TTL_HOURS) * 3600
        self.max_bytes = int(_positive(max_bytes, DEFAULT_MAX_BYTES))
        self.total_bytes = total_bytes
        # several users share the directory; a link is reused only for the same account
        self.owner = hashlib.sha256(owner.encode()).hexdigest()

    @property
    def enabled(self) -> bool:
        return (self.directory is not None and self.directory.is_absolute()
                and self.url.startswith(("https://", "http://")))

    def cleanup(self) -> None:
        """Remove shares older than the lifetime."""
        deadline = time.time() - self.ttl
        for entry in self.directory.iterdir():
            try:
                if (_CODE.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir()
                        and entry.stat().st_mtime < deadline):
                    shutil.rmtree(entry)
            except OSError:
                logger.warning("Cannot remove an expired share")

    def find(self, name: str) -> Optional[tuple[str, datetime]]:
        """A link to this file that is still valid, so repeated calls make no copies."""
        for path in self.directory.glob(f"*/{name}"):
            if _CODE.fullmatch(path.parent.name) and self._owned(path.parent):
                return self._link(path.parent.name, name, path.parent.stat().st_mtime)
        return None

    def _owned(self, folder: Path) -> bool:
        try:
            return (folder / ".owner").read_text() == self.owner
        except OSError:
            return False

    def _used(self) -> int:
        total = 0
        for path in self.directory.glob("*/*"):
            try:
                total += path.stat().st_size
            except OSError:
                pass  # removed meanwhile
        return total

    async def publish(self, name: str, chunks: AsyncIterator[bytes]) -> tuple[str, datetime]:
        room = self.total_bytes - self._used()
        code = secrets.token_urlsafe(32)
        folder = self.directory / code
        folder.mkdir()
        try:
            partial = folder / ".partial"
            size = 0
            head = b""
            with partial.open("xb") as stream:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise ValueError("file is over INVOKEAI_SHARE_MAX_BYTES")
                    if size > room:
                        raise ValueError("the share directory is full")
                    head = (head + chunk[:8])[:8]
                    stream.write(chunk)
            if head[4:8] != b"ftyp":
                raise ValueError("file is not an MP4 video")
            # written by others meanwhile; .partial files count, so the cap holds
            if self._used() > self.total_bytes:
                raise ValueError("the share directory is full")
            (folder / ".owner").touch(mode=0o600)
            (folder / ".owner").write_text(self.owner)
            # explicit, the service umask would hide the file from the web server
            partial.chmod(0o644)
            partial.rename(folder / name)
            folder.chmod(0o755)
            created = folder.stat().st_mtime
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        return self._link(code, name, created)

    @staticmethod
    def valid_name(name: str) -> bool:
        return bool(_NAME.fullmatch(name))

    def _link(self, code: str, name: str, created: float) -> tuple[str, datetime]:
        expires = datetime.fromtimestamp(created + self.ttl, timezone.utc)
        return f"{self.url}/{code}/{quote(name)}", expires


def _positive(raw: str, default: float) -> float:
    try:
        value = float(raw.strip() or default)
    except ValueError:
        value = 0
    if not 0 < value < float("inf"):
        logger.warning("Ignoring an invalid share limit; using %g", default)
        return default
    return value

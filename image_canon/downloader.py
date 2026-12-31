"""Download new image.canon items to disk.

Listings may contain direct links or flat items. This module pages through the
listing, skips content already present in the local manifest, and downloads the
original when available, falling back to the best preview. When an item has no
download link, it asks the API client to presign an S3 URL from the bucket info
and temporary credentials.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .api import ApiError, ImageCanonClient
from .auth import Auth, AuthError, refresh_session

log = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
CHUNK_SIZE = 64 * 1024
MAX_CONCURRENCY = 8

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".heic",
    ".heif",
    ".cr2",
    ".cr3",
    ".hif",
    ".tif",
    ".tiff",
}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".crm", ".mts", ".m2ts", ".avi"}

_EXT_MAP = {
    "JPG": ".jpg",
    "JPEG": ".jpg",
    "CR2": ".cr2",
    "CR3": ".cr3",
    "HIF": ".hif",
    "HEIC": ".heic",
    "HEIF": ".heif",
    "MOV": ".mov",
    "MP4": ".mp4",
    "CRM": ".crm",
    "MTS": ".mts",
    "M2TS": ".m2ts",
    "AVI": ".avi",
    "TIFF": ".tif",
    "PNG": ".png",
}


class DownloadError(RuntimeError):
    pass


@dataclass
class SyncSummary:
    listed: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0

    @property
    def total(self) -> int:
        return self.listed


class Downloader:
    def __init__(
        self,
        auth: Auth,
        api: ImageCanonClient,
        download_dir: Path,
        concurrency: int = 4,
        dry_run: bool = False,
    ) -> None:
        self.auth = auth
        self.api = api
        self.download_dir = Path(download_dir)
        self.concurrency = max(1, min(concurrency, MAX_CONCURRENCY))
        self.dry_run = dry_run
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._manifest_lock = threading.RLock()
        self._manifest: Dict[str, Any] = self._load_manifest()

    # ------------------------------------------------------------- manifest
    def _manifest_path(self) -> Path:
        return self.download_dir / MANIFEST_NAME

    def _load_manifest(self) -> Dict[str, Any]:
        path = self._manifest_path()
        if not path.exists():
            return {"version": 1, "last_sync": None, "files": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            files = data.get("files")
            if not isinstance(files, dict):
                raise ValueError("files is not an object")
            data["files"] = files
            return data
        except Exception as exc:
            backup = path.with_name(path.name + ".bad")
            try:
                os.replace(path, backup)
                log.warning("Manifest was unreadable; moved to %s and starting fresh", backup)
            except OSError:
                log.warning("Manifest was unreadable and could not be backed up: %s", exc)
            return {"version": 1, "last_sync": None, "files": {}}

    def _save_manifest(self) -> None:
        with self._manifest_lock:
            self._manifest["last_sync"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            path = self._manifest_path()
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(self._manifest, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, path)

    def _record(self, content_id: str, entry: Dict[str, Any]) -> None:
        with self._manifest_lock:
            self._manifest.setdefault("files", {})[content_id] = entry
            self._save_manifest()

    def _is_done(self, content_id: str, expected_size: Optional[int] = None) -> bool:
        with self._manifest_lock:
            entry = self._manifest.get("files", {}).get(content_id)
        if not entry:
            return False
        path = self.download_dir / entry.get("filename", "")
        if not path.is_file():
            return False
        recorded = int(entry.get("size") or 0)
        if recorded <= 0:
            return False
        # The manifest is authoritative.  The API's contentLength can refer to
        # an original while we downloaded a preview, so ignore the argument
        # here and trust the recorded size instead.
        return path.stat().st_size == recorded

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _safe_component(value: str, fallback: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value or "").strip("._")
        cleaned = re.sub(r"_{2,}", "_", cleaned)
        if not cleaned:
            cleaned = fallback
        return cleaned[:120]

    @staticmethod
    def _extension(img: Dict[str, Any], url: str) -> Optional[str]:
        from urllib.parse import unquote, urlparse

        path = urlparse(url).path
        name = unquote(path.rsplit("/", 1)[-1])
        suffix = Path(name).suffix.lower()
        if suffix in IMAGE_EXTENSIONS or suffix in VIDEO_EXTENSIONS:
            return suffix

        raw_format = str(img.get("extName") or img.get("format") or "").upper()
        candidate = _EXT_MAP.get(raw_format)
        if candidate:
            return candidate
        if raw_format.endswith(".jpg") or raw_format.endswith(".jpeg"):
            return ".jpg"
        if raw_format.endswith(".heic"):
            return ".heic"
        return None

    @staticmethod
    def _shooting_time(img: Dict[str, Any]) -> Optional[datetime]:
        value = img.get("shootingTime") or img.get("shooting_time") or img.get("createdTime")
        if value is None:
            return None
        if isinstance(value, (int, float)):
            number = float(value)
            if number > 100_000_000_000:
                number /= 1000.0
            try:
                return datetime.fromtimestamp(number, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            pass
        try:
            number = float(text)
            if number > 100_000_000_000:
                number /= 1000.0
            return datetime.fromtimestamp(number, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    def _date_folder(self, img: Dict[str, Any]) -> str:
        taken = self._shooting_time(img)
        if taken is None:
            taken = datetime.now(timezone.utc)
        elif taken.tzinfo is None:
            taken = taken.replace(tzinfo=timezone.utc)
        return f"{taken.year:04d}/{taken.month:02d}"

    @staticmethod
    def _download_url(img: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
        links = img.get("links") or {}
        original = links.get("original")
        download = links.get("download")
        if img.get("originalExists") and original:
            return original, "original"
        if download:
            return download, "download"
        if original:
            return original, "original"
        thumbnail = links.get("largeThumbnail")
        if thumbnail:
            return thumbnail, "thumbnail"
        return None, None

    # ------------------------------------------------------------ downloading
    def _download_to(self, url: str, dest: Path, expected_size: Optional[int]) -> int:
        part = dest.with_name(dest.name + ".part")
        pos = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={pos}-"} if pos else {}

        try:
            with requests.get(
                url,
                headers=headers,
                stream=True,
                timeout=(10, 120),
                allow_redirects=False,
            ) as response:
                if pos and response.status_code == 416:
                    part.unlink(missing_ok=True)
                    return self._download_to(url, dest, expected_size)

                if response.status_code == 200:
                    pos = 0
                    mode = "wb"
                    total = self._content_length(response)
                elif response.status_code == 206:
                    mode = "ab"
                    total = self._range_total(response)
                else:
                    raise DownloadError(
                        f"Download returned HTTP {response.status_code}"
                    )

                content_type = (response.headers.get("Content-Type") or "").lower()
                if "text/html" in content_type:
                    raise DownloadError("Server returned HTML instead of a file")

                with open(part, mode) as handle:
                    for chunk in response.iter_content(CHUNK_SIZE):
                        if chunk:
                            handle.write(chunk)

                actual = part.stat().st_size
                if expected_size is not None and actual != expected_size:
                    raise DownloadError(
                        f"Incomplete download: {actual} of {expected_size} bytes"
                    )
                if total is not None and actual != total:
                    raise DownloadError(
                        f"Incomplete download: {actual} of {total} bytes"
                    )
                os.replace(part, dest)
                return actual
        except requests.RequestException:
            raise DownloadError("Download transport error") from None
        except OSError:
            raise DownloadError("Could not write download") from None

    @staticmethod
    def _content_length(response: requests.Response) -> Optional[int]:
        value = response.headers.get("Content-Length")
        try:
            return int(value) if value is not None else None
        except ValueError:
            return None

    @staticmethod
    def _range_total(response: requests.Response) -> Optional[int]:
        value = response.headers.get("Content-Range", "")
        match = re.search(r"/(\d+)$", value)
        try:
            return int(match.group(1)) if match else None
        except ValueError:
            return None

    # --------------------------------------------------------------- processing
    @staticmethod
    def _content_id(item: Dict[str, Any]) -> str:
        img = item.get("imgInfo") or item
        return str(
            img.get("contentId")
            or img.get("id")
            or img.get("imageId")
            or img.get("s3KeyId")
            or item.get("contentId")
            or item.get("imageId")
            or ""
        ).strip()

    def _process_item(self, item: Dict[str, Any]) -> str:
        img = item.get("imgInfo") or item
        content_id = self._content_id(item)
        if not content_id:
            log.warning("Skipping item without contentId")
            return "failed"

        url, source = self._download_url(img)
        presigned = False
        if not url:
            try:
                url, source = self.api.get_download_url(item, source="original")
                presigned = True
            except Exception as exc:  # noqa: BLE001 - report and skip this item
                log.warning("Could not create download link for %s (%s)", content_id, type(exc).__name__)
                return "failed"

        expected_size = None
        if not presigned and source == "original":
            raw_size = img.get("contentLength") or img.get("size")
            try:
                expected_size = int(raw_size) if raw_size is not None else None
            except (TypeError, ValueError):
                expected_size = None

        if self._is_done(content_id, expected_size):
            return "skipped"

        if self.dry_run:
            log.info("would download %s (%s)", content_id, source or "unknown")
            return "would-download"

        extension = self._extension(img, url)
        if not extension:
            log.warning("Could not determine file extension for %s", content_id)
            return "failed"

        filename = f"{self._date_folder(img)}/{self._safe_component(content_id, 'item')}{extension}"
        dest = self.download_dir / filename
        dest.parent.mkdir(parents=True, exist_ok=True)

        try:
            size = self._download_to(url, dest, expected_size)
        except AuthError:
            raise
        except DownloadError as exc:
            log.warning("Download failed for %s: %s", content_id, exc)
            return "failed"

        self._record(
            content_id,
            {
                "filename": filename,
                "size": size,
                "source": source or "unknown",
                "downloaded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            },
        )
        log.info("downloaded %s (%s, %s bytes)", filename, source or "unknown", size)
        return "downloaded"

    def _download_batch(self, items: List[Dict[str, Any]]) -> SyncSummary:
        summary = SyncSummary(listed=len(items))
        results: List[str] = []

        if self.concurrency == 1 or len(items) == 1:
            for item in items:
                results.append(self._process_item(item))
        else:
            with ThreadPoolExecutor(max_workers=self.concurrency) as executor:
                futures = {executor.submit(self._process_item, item): item for item in items}
                for future in as_completed(futures):
                    try:
                        results.append(future.result())
                    except AuthError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - keep other downloads going
                        log.warning(
                            "Unexpected download error for %s (%s)",
                            self._content_id(futures[future]),
                            type(exc).__name__,
                        )
                        results.append("failed")

        for result in results:
            if result == "downloaded":
                summary.downloaded += 1
            elif result == "skipped":
                summary.skipped += 1
            elif result == "failed":
                summary.failed += 1
            elif result == "would-download":
                summary.downloaded += 1
        return summary

    def _sync_once_inner(self, max_items: Optional[int]) -> SyncSummary:
        total = SyncSummary()
        cursor: Optional[Any] = None
        seen = 0

        while True:
            try:
                items, cursor = self.api.get_file_list(cursor=cursor, limit=100)
            except AuthError:
                refresh_session(self.auth, self.api)
                items, cursor = self.api.get_file_list(cursor=None, limit=100)

            if not items:
                break

            if max_items is not None:
                remaining = max(0, max_items - seen)
                if remaining == 0:
                    break
                items = items[:remaining]

            seen += len(items)
            total.listed += len(items)
            batch = self._download_batch(items)
            total.downloaded += batch.downloaded
            total.skipped += batch.skipped
            total.failed += batch.failed

            if max_items is not None and seen >= max_items:
                break
            if cursor is None:
                break

        self._manifest["last_sync"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        self._save_manifest()
        return total

    def sync_once(self, max_items: Optional[int] = None) -> SyncSummary:
        """Sync once, refreshing auth once and retrying the run if needed."""

        for attempt in range(2):
            try:
                return self._sync_once_inner(max_items)
            except AuthError:
                if attempt == 1:
                    raise
                log.warning("Authentication failed; refreshing token and retrying")
                refresh_session(self.auth, self.api)
        raise AssertionError("unreachable")

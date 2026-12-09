"""Minimal CKAN client shared by every pipeline.

Works with any CKAN portal: City of Toronto (open.toronto.ca) and the
Ontario Data Catalogue (data.ontario.ca). Downloads are cached in data/raw.

* A cached file is downloaded again when the portal reports a newer
  `last_modified` than the one recorded in its .meta.json (publishers such as
  the LTB replace the yearly file in place as months are added).
* If the portal cannot be reached, the last saved package listing and the
  cached files are used, with a warning, so runs work offline.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

from .config import ONTARIO_CKAN, RAW_DIR, TORONTO_CKAN

USER_AGENT = "kinesisiq-pod1-etl/0.1 (open-data research pipeline)"


class CkanClient:
    def __init__(self, base_url: str, timeout: int = 120):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.offline = False

    def action(self, name: str, **params) -> dict:
        r = self.session.get(f"{self.base_url}/api/3/action/{name}", params=params,
                             timeout=self.timeout)
        r.raise_for_status()
        body = r.json()
        if not body.get("success"):
            raise RuntimeError(f"CKAN {name} failed: {body.get('error')}")
        return body["result"]

    def package(self, package_id: str) -> dict:
        cache = RAW_DIR / "_ckan" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', package_id)}.json"
        try:
            pkg = self.action("package_show", id=package_id)
        except requests.RequestException as e:
            if not cache.exists():
                raise
            _warn(f"{self.base_url} unreachable ({type(e).__name__}); using saved listing of {package_id}")
            self.offline = True
            return json.loads(cache.read_text(encoding="utf-8"))
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(pkg), encoding="utf-8")
        return pkg

    def resource(self, resource_id: str) -> dict:
        return self.action("resource_show", id=resource_id)

    def find_resource(self, package_id: str, name_pattern: str) -> dict:
        """First resource in the package whose name matches the regex."""
        pkg = self.package(package_id)
        for res in pkg["resources"]:
            if re.search(name_pattern, res.get("name") or "", re.I):
                return res
        names = [r.get("name") for r in pkg["resources"]]
        raise LookupError(f"no resource matching {name_pattern!r} in {package_id}: {names}")

    def download(self, resource: dict, dest_dir: Path | None = None,
                 refresh: bool = False) -> Path:
        """Download a resource to data/raw/<package>/<file>.

        The cached copy is reused unless refresh is set or the portal reports a
        newer last_modified than the cached copy's .meta.json.

        Writes a .meta.json next to the file recording where and when it came
        from, so the report can cite the exact resource.
        """
        url = resource["url"]
        fname = url.rsplit("/", 1)[-1].split("?")[0] or f"{resource['id']}.dat"
        dest_dir = Path(dest_dir or RAW_DIR / resource.get("package_id", "misc"))
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / fname
        meta_path = dest.with_name(dest.name + ".meta.json")
        remote_modified = resource.get("last_modified") or resource.get("metadata_modified")
        if dest.exists() and not refresh:
            if self.offline:
                return dest
            cached = json.loads(meta_path.read_text()) if meta_path.exists() else {}
            if not remote_modified or cached.get("last_modified") == remote_modified:
                return dest
            _warn(f"{fname}: portal copy updated {remote_modified} "
                  f"(cached {cached.get('last_modified')}); downloading again")
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with self.session.get(url, stream=True, timeout=self.timeout) as r:
                r.raise_for_status()
                with open(tmp, "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
        except requests.RequestException as e:
            if dest.exists() and not refresh:
                _warn(f"{fname}: download failed ({type(e).__name__}); using cached copy")
                return dest
            raise
        tmp.replace(dest)
        meta = {
            "portal": self.base_url,
            "resource_id": resource["id"],
            "resource_name": resource.get("name"),
            "url": url,
            "last_modified": remote_modified,
            "downloaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        meta_path.write_text(json.dumps(meta, indent=2))
        return dest


def _warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def toronto() -> CkanClient:
    return CkanClient(TORONTO_CKAN)


def ontario() -> CkanClient:
    return CkanClient(ONTARIO_CKAN)

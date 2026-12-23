#!/usr/bin/env python3
import os
import re
from pathlib import Path

from daxxl.defs import CACHE_DIR
from daxxl.gtnh_logger import get_logger
from daxxl.models.gtnh_config import GTNHConfig
from daxxl.models.gtnh_version import ExtraAsset, GTNHVersion
from daxxl.models.versionable import Versionable

log = get_logger(__name__)

# this regex filtering will make it safe to use on windows,
# see https://gist.github.com/doctaphred/d01d05291546186941e1b7ddc02034d3
# '\' is excluded because it's used when stringifying a Path object

forbidden_chars = re.compile(r'[<>:"\/|\?\*]')


def sanitize(to_sanitize: str) -> str:
    return re.sub(forbidden_chars, "_", to_sanitize)


def github_asset_id(url: str | None) -> str | None:
    match = re.fullmatch(r"https://api\.github\.com/repos/[^/]+/[^/]+/releases/assets/([1-9][0-9]*)", url or "")
    return match[1] if match else None


def ensure_cache_dir(asset: Versionable | None = None) -> Path:
    os.makedirs(CACHE_DIR, exist_ok=True)
    if asset is not None:
        path: Path = CACHE_DIR / sanitize(asset.versionable_type.value) / sanitize(asset.name)

        os.makedirs(path, exist_ok=True)

    return CACHE_DIR


def get_asset_version_cache_location(asset: Versionable, version: GTNHVersion, extra_asset_suffix: str | None = None) -> Path:
    cache_dir = ensure_cache_dir(asset)
    if extra_asset_suffix == "version.json":
        # Every release publishes this same filename; never share it between versions.
        filename = sanitize(f"{asset.name}-{version.version_tag}-version.json")
        return cache_dir / sanitize(asset.versionable_type.value) / sanitize(asset.name) / filename

    subasset: GTNHVersion | ExtraAsset = version
    if extra_asset_suffix is not None:
        for extra_asset in version.extra_assets:
            if extra_asset.filename is not None and extra_asset.filename.endswith(extra_asset_suffix):
                subasset = extra_asset
                break
        if subasset is version:
            raise FileNotFoundError(f"Could not find an asset with suffix {extra_asset_suffix} for {version.filename}")
    directory = cache_dir / sanitize(asset.versionable_type.value) / sanitize(asset.name)
    if isinstance(asset, GTNHConfig):
        identity = github_asset_id(subasset.download_url)
        directory /= f"github-{identity}" if identity else "unidentified"
    elif subasset is version and version.origin is not None:
        directory = cache_dir / "jars" / (version.sha256 or version.origin.digests.get("sha256") or "unverified")
    if isinstance(asset, GTNHConfig) or version.origin is not None:
        directory.mkdir(parents=True, exist_ok=True)
    return directory / sanitize(str(subasset.filename))

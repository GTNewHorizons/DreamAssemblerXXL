from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import Field, root_validator, validator

from daxxl.defs import VersionableType
from daxxl.gtnh_logger import get_logger
from daxxl.models.artifact import ExternalMirror, GitHubOrigin, Origin, Platform, PlatformFiles, valid_digest
from daxxl.models.base import GTNHBaseModel
from daxxl.utils import AttributeDict

log = get_logger(__name__)


class CurseFile(GTNHBaseModel):
    project_no: str
    file_no: str


class ModrinthFile(GTNHBaseModel):
    sha1: str
    sha512: str


class ExtraAsset(GTNHBaseModel):
    filename: str | None = Field(default=None)
    download_url: str | None = Field(default=None)
    browser_download_url: str | None = Field(default=None)
    maven_url: str | None = Field(default=None)


class GTNHVersion(GTNHBaseModel):
    version_tag: str
    changelog: str = Field(default="")
    prerelease: bool = Field(default=False)
    tagged_at: datetime | None = Field(default=None)

    # Primary Download Info
    filename: str | None = Field(default=None)
    download_url: str | None = Field(default=None)
    browser_download_url: str | None = Field(default=None)
    maven_url: str | None = Field(default=None)

    # Secondary Download info
    curse_file: CurseFile | None = Field(default=None)
    modrinth_file: ModrinthFile | None = Field(default=None)
    extra_assets: list[ExtraAsset] = Field(default=[])
    origin: Origin | None = None
    sha256: str | None = None
    required_mirrors: list[Platform] = Field(default_factory=list)
    platform_files: PlatformFiles = Field(default_factory=PlatformFiles)
    external_mirror: ExternalMirror | None = None

    @validator("sha256")
    def check_sha256(cls, value: str | None) -> str | None:
        return valid_digest(value, "sha256") if value is not None else None

    @root_validator(skip_on_failure=True)
    def check_origin(cls, values):
        origin = values.get("origin")
        files = values["platform_files"]
        if origin is not None and origin.type in {"curseforge", "modrinth"} and getattr(files, origin.type) is not None:
            raise ValueError("A native origin cannot also be a mirror")
        return values

    @property
    def jar_url(self) -> str | None:
        return self.origin.download_url if self.origin is not None else self.download_url

    @property
    def jar_page(self) -> str | None:
        return self.origin.browser_download_url if self.origin is not None else self.browser_download_url


def version_from_release(
    release: AttributeDict,
    versionable_type: VersionableType,
    repo: str | None = None,
    *,
    recorded_origin: GitHubOrigin | None = None,
) -> GTNHVersion | None:
    """
    Get ModVersion and assets from a GitRelease
    :param release: GithubRelease
    :return: ModVersion
    """
    version = release.tag_name
    asset, extra_assets = get_asset(release, versionable_type, reject_ambiguous=repo is not None, recorded_origin=recorded_origin)

    if not asset:
        return None

    kwargs: dict[str, Any] = {"download_url": asset.url, "browser_download_url": asset.browser_download_url}
    if repo:
        digest = asset.get("digest")
        sha256 = valid_digest(digest.removeprefix("sha256:"), "sha256") if digest else None
        kwargs = {
            "origin": GitHubOrigin(repo=repo, asset_id=asset.id, **kwargs, digests={"sha256": sha256} if sha256 else {}),
            "sha256": sha256,
        }
    return GTNHVersion(
        version_tag=version,
        changelog=release.body or "",
        prerelease=release.prerelease,
        tagged_at=asset.created_at,
        filename=asset.name,
        **kwargs,
        extra_assets=[
            ExtraAsset(
                filename=extra_asset.name,
                download_url=extra_asset.url,
                browser_download_url=extra_asset.browser_download_url,
            )
            for extra_asset in extra_assets
        ],
    )


def get_asset(
    release: AttributeDict,
    versionable_type: VersionableType,
    *,
    reject_ambiguous: bool = False,
    recorded_origin: GitHubOrigin | None = None,
) -> tuple[AttributeDict | None, list[AttributeDict]]:
    """
    Get mod assets from a release; excludes dev, source, and api jars
    :param release: A github release
    :return: A github release asset
    """
    tag_name = release.tag_name
    is_dev = tag_name.endswith("-dev")

    release_assets = [AttributeDict(a) for a in release.assets]
    main_assets = []
    extra_assets = []
    for asset in release_assets:
        asset_name = asset.name

        if is_dev:
            # A dev release will have two "-dev" suffixes, so remove the first one
            asset_name = asset_name.replace("-dev", "", 1)

        if versionable_type == VersionableType.mod:
            if asset_name == "version.json":
                extra_assets.append(asset)
                continue
            if asset_name.endswith("forgePatches.jar"):
                extra_assets.append(asset)
                continue
            if asset_name.endswith(("multimc.zip", "-curse.zip")):
                extra_assets.append(asset)
                continue
            if not asset_name.endswith(".jar") or any(
                asset_name.endswith(s)
                for s in [
                    "dev.jar",
                    "dev-preshadow.jar",
                    "predowngrade.jar",
                    "deobf.jar",
                    "lib.jar",
                    "src.jar",
                    "sources.jar",
                    "api.jar",
                    "api2.jar",
                    "javadoc.jar",
                    "processor.jar",
                    "forgePatches.jar",
                ]
            ):
                continue
        elif versionable_type == VersionableType.config:
            if not asset_name.endswith(".zip"):
                continue

        main_assets.append(asset)

    if recorded_origin is not None:
        matching_assets = [
            asset
            for asset in main_assets
            if (
                asset.get("id") == recorded_origin.asset_id
                if recorded_origin.asset_id is not None
                else recorded_origin.download_url is not None and recorded_origin.download_url in (asset.get("url"), asset.get("browser_download_url"))
            )
        ]
        if matching_assets:
            main_assets = matching_assets
    if len(main_assets) > 1 and reject_ambiguous:
        raise ValueError(f"Ambiguous primary JAR for {tag_name!r}: {', '.join(asset.name for asset in main_assets)}")
    return main_assets[-1] if main_assets else None, extra_assets

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import orjson
from colorama import Fore
from pydantic import Field, StrictBool, StrictStr, validator

from daxxl.defs import GTNH_DEV_CYCLE, RELEASE_MANIFEST_DIR, DevRelease, Side
from daxxl.exceptions import InvalidReleaseException
from daxxl.gtnh_logger import get_logger
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.base import GTNHBaseModel
from daxxl.models.mod_info import GTNHModInfo
from daxxl.models.mod_version_info import ModVersionInfo
from daxxl.services.catalog_store import JsonObject, checked_id, json_text, read_object
from daxxl.services.counter_service import CounterService
from daxxl.utils import atomic_write_text

log = get_logger(__name__)


class ReleaseFields(GTNHBaseModel):
    version: str = Field(default=DevRelease.EXPERIMENTAL.value)
    last_version: str | None = Field(default=None)
    last_updated: datetime = Field(default_factory=lambda: datetime.now(UTC))

    # ModName, Version
    config: StrictStr

    class Config(GTNHBaseModel.Config):
        extra = "forbid"


class Selection(GTNHBaseModel):
    version_tag: StrictStr
    side: Side

    class Config(GTNHBaseModel.Config):
        extra = "forbid"

    @validator("side")
    def included(cls, value: Side) -> Side:
        if value == Side.NONE:
            raise ValueError("NONE is not an included selection")
        return value


class ManifestV2(ReleaseFields):
    version: StrictStr = Field(...)
    schema_version: Literal[2]
    visible: StrictBool
    mods: dict[StrictStr, Selection]

    @validator("mods", pre=True)
    def require_mod_object(cls, selections):
        if not isinstance(selections, dict):
            raise ValueError("Expected a mods object")
        return selections

    @validator("mods", pre=True, each_item=True)
    def require_selection_object(cls, selection):
        if not isinstance(selection, (dict, Selection)):
            raise ValueError("Expected a mod selection object")
        return selection

    @validator("mods")
    def check_ids(cls, selections: dict[str, Selection]) -> dict[str, Selection]:
        for mod_id in selections:
            checked_id(mod_id)
        return selections


class ManifestV1(ReleaseFields):
    github_mods: dict[StrictStr, ModVersionInfo | StrictStr]
    external_mods: dict[StrictStr, ModVersionInfo | StrictStr]

    @validator("github_mods", "external_mods", pre=True)
    def require_mod_object(cls, selections):
        if not isinstance(selections, dict):
            raise ValueError("Expected a legacy mod section object")
        return selections


class GTNHRelease(ReleaseFields):
    visible: bool = True
    mods: dict[str, Selection] | None = None
    github_mods: dict[str, ModVersionInfo] = Field(default_factory=dict)
    external_mods: dict[str, ModVersionInfo] = Field(default_factory=dict)

    def selections(self, assets: AvailableAssets) -> tuple[dict[str, tuple[GTNHModInfo, ModVersionInfo]], list[str]]:
        by_id = assets.mods_by_id()
        result = {}
        errors = []
        if self.mods is not None:
            for mod_id, info in self.mods.items():
                if mod := by_id.get(mod_id):
                    result[mod_id] = mod, ModVersionInfo(version=info.version_tag, side=info.side)
                else:
                    errors.append(f"catalog ID {mod_id!r} not found")
            return result, errors

        by_name = {mod.name: (mod_id, mod) for mod_id, mod in by_id.items()}
        for section, mods in (("github_mods", self.github_mods), ("external_mods", self.external_mods)):
            for name, info in mods.items():
                pair = by_name.get(name)
                if pair is None or pair[1].is_github() != (section == "github_mods"):
                    errors.append(f"{section}: mod {name!r} not found")
                    continue
                mod_id, mod = pair
                result[mod_id] = mod, ModVersionInfo(version=info.version, side=info.side or mod.side)
        return result, errors

    def as_v2(self, assets: AvailableAssets) -> tuple[ManifestV2, list[str]]:
        resolved, errors = self.selections(assets)
        data = ManifestV2(
            schema_version=2,
            version=self.version,
            last_version=self.last_version,
            last_updated=self.last_updated,
            config=self.config,
            visible=self.visible,
            mods={key: Selection(version_tag=info.version, side=info.side or mod.side) for key, (mod, info) in resolved.items() if info.side != Side.NONE},
        )
        return data, errors

    def validate_release(self, available_assets: AvailableAssets) -> None:
        """
        Validate's a release against `available_mods`
        :param available_assets: A list of available github and external mods
        :raises InvalidReleaseException: if the release references missing or misclassified assets
        """
        errors: list[str] = []

        if not available_assets.config.has_version(self.config):
            errors.append(f"config version {self.config!r} not found")

        selected, unresolved = self.selections(available_assets)
        errors.extend(unresolved)
        for mod, info in selected.values():
            if info.side != Side.NONE and not mod.has_version(info.version):
                errors.append(f"version {info.version!r} not found for mod {mod.name!r}")

        if errors:
            raise InvalidReleaseException(f"Invalid release {self.version!r}:\n- " + "\n- ".join(errors))

    def get_display_version(self, counter_service: CounterService, with_date: bool = False) -> str:
        if not self.is_dev_version:
            return self.version

        release_type = DevRelease(self.version)
        count = counter_service.get_dev_release_count(release_type)

        if not with_date:
            return f"{GTNH_DEV_CYCLE} ({release_type.value.capitalize()} {count})"
        date_str = self.last_updated.strftime("%Y-%m-%d")
        return f"{GTNH_DEV_CYCLE} ({release_type.value.capitalize()} {count}) - {date_str}"

    @property
    def is_dev_version(self) -> bool:
        try:
            DevRelease(self.version)
            return True
        except ValueError:
            return False


def parse_manifest(data: JsonObject) -> GTNHRelease:
    if "schema_version" in data:
        if type(data["schema_version"]) is not int or data["schema_version"] != 2:
            raise ValueError(f"Unsupported manifest schema {data['schema_version']!r}")
        return GTNHRelease.parse_obj(ManifestV2.parse_obj(data).dict(exclude={"schema_version"}))

    legacy = ManifestV1.parse_obj(data)
    return GTNHRelease(
        version=legacy.version,
        last_version=legacy.last_version,
        last_updated=legacy.last_updated,
        config=legacy.config,
        github_mods={name: ModVersionInfo(version=entry) if isinstance(entry, str) else entry for name, entry in legacy.github_mods.items()},
        external_mods={name: ModVersionInfo(version=entry) if isinstance(entry, str) else entry for name, entry in legacy.external_mods.items()},
    )


def load_release(release: str, directory: Path = RELEASE_MANIFEST_DIR) -> GTNHRelease | None:
    if Path(release).name != release or not release or ":" in release or "\\" in release:
        raise ValueError(f"Invalid release name {release!r}")
    release_file = directory / (release + ".json")
    if not release_file.exists():
        log.error(f"Release `{Fore.LIGHTRED_EX}{release_file}{Fore.RESET}` not found!")
        return None

    return parse_manifest(read_object(release_file))


def save_release(release: GTNHRelease, assets: AvailableAssets, update: bool = False) -> bool:
    if Path(release.version).name != release.version or not release.version or ":" in release.version or "\\" in release.version:
        raise ValueError(f"Invalid release name {release.version!r}")
    release_file = RELEASE_MANIFEST_DIR / (release.version + ".json")
    if not update and release_file.exists():
        log.error(f"Release `{Fore.LIGHTRED_EX}{release_file}{Fore.RESET}` already exists and update not specified!")
        return False

    manifest, errors = release.as_v2(assets)
    if errors:
        raise InvalidReleaseException(f"Invalid release {release.version!r}:\n- " + "\n- ".join(errors))
    atomic_write_text(release_file, json_text(orjson.loads(manifest.json())), newline="\n")
    log.info(f"Saved release file `{Fore.GREEN}{release_file}{Fore.RESET}`")
    return True

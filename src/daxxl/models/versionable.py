import bisect
from collections.abc import Iterator
from contextlib import contextmanager

try:
    from packaging.version import LegacyVersion
except ImportError:
    from packaging_legacy.version import LegacyVersion

from pydantic import BaseModel, Field

from daxxl.defs import VersionableType
from daxxl.gtnh_logger import get_logger
from daxxl.models.gtnh_version import GTNHVersion

log = get_logger(__name__)


class Versionable(BaseModel):
    name: str
    latest_version: str
    needs_attention: bool = Field(default=False)
    private: bool = Field(default=False)

    versions: list[GTNHVersion] = Field(default_factory=list)
    versionable_type: VersionableType = Field(default=VersionableType.mod, alias="type")

    def add_version(self, version: GTNHVersion) -> None:
        idx = self.get_version_idx(version.version_tag)
        if idx is not None:
            self.versions[idx] = version
        else:
            bisect.insort_right(self.versions, version, key=version_sort_key)
        self.__fields_set__.add("versions")
        self.reset_latest()

    def delete_version(self, version: GTNHVersion) -> bool:
        return self.delete_version_tag(version.version_tag)

    def delete_version_tag(self, version_tag: str) -> bool:
        idx = self.get_version_idx(version_tag)

        if idx is not None:
            del self.versions[idx]
            if self.versions:
                self.reset_latest()
            else:
                self.latest_version = ""
            return True

        return False

    def reset_latest(self) -> bool:
        latest_version = self.get_latest_version()
        if latest_version is not None and self.latest_version != latest_version.version_tag:
            self.latest_version = latest_version.version_tag
            self.needs_attention = False
            return True
        return False

    def get_latest_version(self, *, exclude_pre: bool = False) -> GTNHVersion | None:
        return next((version for version in reversed(self.versions) if not exclude_pre or not version.version_tag.endswith("-pre")), None)

    def get_version(self, version: str) -> GTNHVersion | None:
        idx = self.get_version_idx(version)
        if idx is not None:
            return self.versions[idx]
        return None

    def get_version_idx(self, version: str) -> int | None:
        comparable = LegacyVersion(version)
        i = bisect.bisect_left(self.versions, comparable, key=version_sort_key)
        while i < len(self.versions) and version_sort_key(self.versions[i]) == comparable:
            if self.versions[i].version_tag == version:
                return i
            i += 1
        return None

    def has_version(self, version: str) -> bool:
        return self.get_version_idx(version) is not None

    def get_versions(self, left: str | None, right: str) -> list[GTNHVersion]:
        left_idx = self.get_version_idx(left) if left is not None else 0
        right_idx = self.get_version_idx(right)
        if left_idx is None or right_idx is None:
            return []
        step = 1 if left_idx <= right_idx else -1
        return [self.versions[index] for index in range(left_idx, right_idx + step, step)]


@contextmanager
def full_version_refresh(asset: Versionable, latest_version_floor: str = "") -> Iterator[None]:
    """
    Clear `asset`'s known versions so they can be rebuilt from scratch, putting them back if the
    rebuild fails.

    Without the rollback a failed refresh leaves the asset with an empty version list, which the
    next successful save then writes to the asset manifest, losing the versions for good.

    :param asset: the asset whose versions are being rebuilt
    :param latest_version_floor: what `latest_version` is reset to, low enough that every
        rediscovered tag compares as newer
    :return: None
    """
    previous_versions = asset.versions
    previous_latest_version = asset.latest_version
    previous_needs_attention = asset.needs_attention
    asset.versions = []
    asset.latest_version = latest_version_floor
    try:
        yield
        if not asset.versions:
            raise ValueError(f"No usable releases found for {asset.name}; kept its existing history.")
    except BaseException:
        asset.versions = previous_versions
        asset.latest_version = previous_latest_version
        asset.needs_attention = previous_needs_attention
        raise


def version_sort_key(version: GTNHVersion) -> LegacyVersion:
    return LegacyVersion(version.version_tag)


def version_is_newer(test_version: str, existing_version: str) -> bool:
    return bool(LegacyVersion(test_version) > LegacyVersion(existing_version))


def version_is_older(test_version: str, existing_version: str) -> bool:
    return bool(LegacyVersion(test_version) < LegacyVersion(existing_version))

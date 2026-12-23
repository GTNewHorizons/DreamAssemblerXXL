from pydantic import Field

from daxxl.models.base import GTNHBaseModel
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.versionable import Versionable

CONFIG_REPO_NAME = "GT-New-Horizons-Modpack"


class GTNHConfig(GTNHBaseModel, Versionable):
    repo_url: str
    archived_versions: list[str] = Field(default_factory=list)

    def get_latest_version(self, *, exclude_pre: bool = False) -> GTNHVersion | None:
        return next(
            (
                version
                for version in reversed(self.versions)
                if version.version_tag not in self.archived_versions and (not exclude_pre or not version.version_tag.endswith("-pre"))
            ),
            None,
        )

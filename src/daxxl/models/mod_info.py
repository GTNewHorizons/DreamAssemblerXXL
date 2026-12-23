# Using LegacyVersion because we want everything to be comparable
from typing import Literal

from pydantic import Field, PrivateAttr, StrictStr

from daxxl.defs import UNKNOWN, ModSource, Side
from daxxl.gtnh_logger import get_logger
from daxxl.models.artifact import GitHubTracking, Platform, PositiveID
from daxxl.models.base import GTNHBaseModel
from daxxl.models.versionable import Versionable

log = get_logger(__name__)


class GTNHModInfo(GTNHBaseModel, Versionable):
    license: str | None = Field(default=UNKNOWN)
    repo_url: str | None = Field(default=None)
    maven: str | None = Field(default=None)
    side: Side = Field(default=Side.BOTH)
    source: ModSource = Field(default=ModSource.github)

    external_url: str | None = Field(default=None)
    project_id: str | None = Field(default=None)
    slug: str | None = Field(default=None)

    disabled: bool = Field(default=False)
    curseforge_project_id: PositiveID | None = None
    modrinth_project_id: StrictStr | None = None
    auto_update: GitHubTracking | None = None
    expected_mirror_platforms: list[Platform] = Field(default_factory=list)
    legacy_section: Literal["github_mods", "external_mods"] | None = None
    _catalog_id: str | None = PrivateAttr(default=None)

    def is_github(self) -> bool:
        if self.legacy_section is not None:
            return self.legacy_section == "github_mods"
        if "auto_update" in self.__fields_set__:
            return self.auto_update is not None
        return self.source == ModSource.github

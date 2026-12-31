from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import StrictStr

from daxxl.defs import Side
from daxxl.models.base import GTNHBaseModel

if TYPE_CHECKING:
    from daxxl.models.mod_info import GTNHModInfo


class ModVersionInfo(GTNHBaseModel):
    version: StrictStr
    side: Side | None = None

    class Config(GTNHBaseModel.Config):
        extra = "forbid"

    @classmethod
    def create(cls, version: str | None = None, mod: GTNHModInfo | None = None, side: Side | None = None) -> ModVersionInfo:
        if version is None and mod is not None:
            version = mod.latest_version

        if side is None and mod is not None:
            side = mod.side

        if not version:
            raise ValueError("Version or a mod with a latest version must be provided")

        return ModVersionInfo(version=version, side=side)

    def __str__(self) -> str:
        if not self.side:
            return self.version
        else:
            return f"{self.version}@{self.side}"

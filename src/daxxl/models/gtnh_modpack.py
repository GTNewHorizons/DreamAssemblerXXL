from __future__ import annotations

from colorama import Fore
from pydantic import Field

from daxxl.defs import Side
from daxxl.gtnh_logger import get_logger
from daxxl.models.base import GTNHBaseModel

log = get_logger(__name__)


class GTNHModpack(GTNHBaseModel):
    releases: set[str] = Field(default_factory=set)
    server_exclusions: list[str] = Field(default_factory=list)
    client_exclusions: list[str] = Field(default_factory=list)
    client_java8_exclusions: list[str] = Field(default_factory=list)
    server_java8_exclusions: list[str] = Field(default_factory=list)
    client_java9_exclusions: list[str] = Field(default_factory=list)
    server_java9_exclusions: list[str] = Field(default_factory=list)

    @staticmethod
    def exclusion_field(side: Side, java: str | None = None) -> str:
        if side not in {Side.CLIENT, Side.SERVER} or java not in {None, "java8", "java9"}:
            raise ValueError(f"Invalid exclusion scope: {side} / {java}")
        return f"{side.value.lower()}_{java + '_' if java else ''}exclusions"

    def add_exclusion(self, side: Side, exclusion: str, *, java: str | None = None) -> bool:
        field = self.exclusion_field(side, java)
        paths = getattr(self, field)
        exclusion = exclusion.replace("\\", "/")
        if any(path.replace("\\", "/") == exclusion for path in paths):
            log.warn(f"{Fore.YELLOW}{exclusion} is already in {field}{Fore.RESET}")
            return False
        setattr(self, field, [*paths, exclusion])
        log.info(f"{Fore.GREEN}{exclusion} has been added to {field}{Fore.RESET}")
        return True

    def delete_exclusion(self, side: Side, exclusion: str, *, java: str | None = None) -> bool:
        field = self.exclusion_field(side, java)
        paths = getattr(self, field)
        exclusion = exclusion.replace("\\", "/")
        remaining = [path for path in paths if path.replace("\\", "/") != exclusion]
        if remaining == paths:
            log.warn(f"{Fore.YELLOW}{exclusion} is not in {field}{Fore.RESET}")
            return False
        setattr(self, field, remaining)
        log.info(f"{Fore.GREEN}{exclusion} has been removed from {field}{Fore.RESET}")
        return True

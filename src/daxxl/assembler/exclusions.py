from collections.abc import Iterable
from pathlib import PurePosixPath


class Exclusions:
    exclusions: list[str]

    def __init__(self, exclusions: list[str]) -> None:
        self.exclusions = exclusions

    def __contains__(self, item: str) -> bool:
        obj = PurePosixPath(item.replace("\\", "/"))
        for exclu in self.exclusions:
            exclu = exclu.replace("\\", "/")
            if obj == PurePosixPath(exclu):  # if the file is explicitely listed as excluded
                return True
            if PurePosixPath(exclu) in obj.parents:  # if a file is in an excluded folder
                return True

            if exclu.endswith("*") and PurePosixPath(exclu[:-1]) in obj.parents:
                return True

        return False

    def append(self, exclusion: str) -> None:
        self.exclusions.append(exclusion)

    def extend(self, exclusions: Iterable[str]) -> None:
        self.exclusions.extend(exclusions)

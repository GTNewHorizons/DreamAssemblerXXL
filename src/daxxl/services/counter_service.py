from pathlib import Path

from daxxl.defs import ROOT_DIR, DevRelease
from daxxl.exceptions import InvalidDailyIDException, InvalidExperimentalIDException
from daxxl.services.catalog_store import counter_path, json_text, read_counter, write_if_changed


class CounterService:
    def __init__(self, root: Path = ROOT_DIR) -> None:
        self.root = root

    def get_dev_release_count(self, release_type: DevRelease) -> int:
        return read_counter(self.root, release_type)["latest"]

    def set_dev_release_id(self, release_type: DevRelease, build_id: int) -> None:
        state = read_counter(self.root, release_type)
        if build_id <= state["latest"]:
            error = InvalidDailyIDException if release_type == DevRelease.DAILY else InvalidExperimentalIDException
            raise error(f"Cannot set {release_type.value} id to {build_id}: it must be greater than {state['latest']}")
        state["latest"] = build_id
        write_if_changed(counter_path(self.root, release_type), json_text(state))

    def increment_dev_build_id(self, release_type: DevRelease) -> None:
        self.set_dev_release_id(release_type, self.get_dev_release_count(release_type) + 1)

    def set_last_successful_dev_build_id(self, release_type: DevRelease, build_id: int) -> None:
        state = read_counter(self.root, release_type)
        state["latest_successful"] = build_id
        write_if_changed(counter_path(self.root, release_type), json_text(state))

    def get_last_successful_dev_build_id(self, release_type: DevRelease) -> int:
        return read_counter(self.root, release_type)["latest_successful"]

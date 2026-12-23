from pathlib import Path

from daxxl.defs import GTNH_MODPACK_FILE, ROOT_DIR, Side
from daxxl.gtnh_logger import get_logger
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.utils import atomic_write_text, file_write_lock

log = get_logger(__name__)


class ModpackPersistenceService:
    def __init__(self) -> None:
        self.manifest_path: Path = ROOT_DIR / GTNH_MODPACK_FILE

    def load(self) -> GTNHModpack:
        log.debug(f"Loading GTNH Modpack from {self.manifest_path}")
        with open(self.manifest_path, encoding="utf-8") as f:
            return GTNHModpack.parse_raw(f.read())

    def lock(self):
        return file_write_lock(self.manifest_path.parent / "cache" / "release-index.lock")

    def save(self, mod_pack: GTNHModpack) -> None:
        log.debug(f"Saving modpack asset to {self.manifest_path}")
        dumped = mod_pack.json(by_alias=True, exclude_unset=True, exclude_none=True, exclude_defaults=True)
        if dumped:
            atomic_write_text(self.manifest_path, dumped)
        else:
            log.error("Save aborted, empty save result")

    def update_exclusion(self, mod_pack: GTNHModpack, side: Side, path: str, *, remove: bool, java: str | None = None) -> bool:
        with self.lock():
            current = self.load()
            changed = current.delete_exclusion(side, path, java=java) if remove else current.add_exclusion(side, path, java=java)
            if changed:
                self.save(current)
            for field in current.__fields__:
                if field.endswith("_exclusions"):
                    setattr(mod_pack, field, getattr(current, field))
        return changed

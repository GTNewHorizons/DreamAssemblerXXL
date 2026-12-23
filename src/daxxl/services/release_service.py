from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path

from colorama import Fore

from daxxl.defs import RELEASE_MANIFEST_DIR, DevRelease
from daxxl.exceptions import ReleaseNotFoundException
from daxxl.gtnh_logger import get_logger
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import GTNHRelease, load_release, release_manifest_path, release_manifest_text, save_release
from daxxl.services.catalog_store import CatalogStore
from daxxl.services.modpack_persistence import ModpackPersistenceService
from daxxl.utils import atomic_write_text

log = get_logger(__name__)


class ReleaseService:
    def __init__(
        self,
        mod_pack: GTNHModpack,
        assets: AvailableAssets | None = None,
        persistence: ModpackPersistenceService | None = None,
        *,
        catalog: CatalogStore | None = None,
    ) -> None:
        self.mod_pack = mod_pack
        self.assets = assets
        self.persistence = persistence
        self.catalog = catalog

    def _checked_manifest(self, name: str, revision: bytes | None, indexed: set[str]) -> Path:
        path = release_manifest_path(name, RELEASE_MANIFEST_DIR)
        if revision is not None:
            try:
                current = sha256(path.read_bytes()).digest() if name in indexed else None
            except FileNotFoundError:
                current = None
            if current != revision:
                raise ValueError(f"Release {name!r} changed or was deleted on disk. Reopen it before writing.")
        return path

    def add_release(self, release: GTNHRelease, update: bool = False, *, revision: bytes | None = None, source: tuple[str, bytes] | None = None) -> bool:
        log.info(f"Adding Release `{Fore.GREEN}{release.version}{Fore.RESET}`")
        release.validate_rolling_baseline()
        if self.assets is None:
            raise ValueError("The catalog is required to save a release")
        if update and revision is None:
            raise ValueError(f"Open release {release.version!r} before updating it.")
        name = release.version
        persistence = self.persistence
        with (
            self.catalog._write_lock() if self.catalog is not None else nullcontext(),
            persistence.lock() if persistence is not None else nullcontext(),
        ):
            assets = self.catalog.load() if self.catalog is not None else self.assets
            release.validate_release(assets)
            current = persistence.load() if persistence is not None else self.mod_pack
            path = self._checked_manifest(name, revision, current.releases)
            if source is not None:
                self._checked_manifest(source[0], source[1], current.releases)
            stored = load_release(name, path.parent) if update else None
            if (previous := release.last_version) and (release.is_dev_version or not (stored is not None and stored.last_version == previous)):
                if previous == name or previous not in current.releases or load_release(previous, RELEASE_MANIFEST_DIR) is None:
                    raise ValueError(f"Previous release {previous!r} is unavailable or refers to itself. Reopen the source before saving.")
            if not update and name in current.releases:
                log.error(f"Release {name!r} already exists, and update was not specified.")
                return False
            if not update and path.exists():
                raise ValueError(f"{path.name} already exists outside the release index. Resolve the unindexed manifest before creating {name!r}.")
            install = persistence is not None and name not in current.releases
            if install and persistence is not None:
                updated = current.copy(update={"releases": current.releases | {name}})
                persistence.save(updated)
            try:
                saved = save_release(release, assets, update=update)
            except (Exception, KeyboardInterrupt):
                if install and persistence is not None:
                    persistence.save(current)
                raise
            if not saved:
                if install and persistence is not None:
                    persistence.save(current)
                return False
            self.mod_pack.releases = current.releases | {name}
        return True

    def rotate_release(self, release: GTNHRelease, existing: GTNHRelease, previous: GTNHRelease | None) -> None:
        release.validate_rolling_baseline()
        if self.assets is None:
            raise ValueError("The catalog is required to save a release")
        previous_name = f"previous_{release.version}"
        persistence = self.persistence
        with (
            self.catalog._write_lock() if self.catalog is not None else nullcontext(),
            persistence.lock() if persistence is not None else nullcontext(),
        ):
            index = persistence.load() if persistence is not None else self.mod_pack
            previous_path = release_manifest_path(previous_name, RELEASE_MANIFEST_DIR)
            if previous is None or previous_name not in index.releases or not previous_path.is_file():
                raise ReleaseNotFoundException(
                    f"Cannot rotate {release.version}: snapshot {previous_name!r} is unavailable. "
                    f"Restore {previous_path} and its entry in gtnh-modpack.json before retrying."
                )
            assets = self.catalog.load() if self.catalog is not None else self.assets
            release.validate_release(assets)
            existing.validate_release(assets)
            baseline = None if existing.last_version == previous_name else existing.last_version
            previous_text = release_manifest_text(existing.copy(update={"version": previous_name, "visible": False, "last_version": baseline}), assets)
            release_text = release_manifest_text(release, assets)
            release_path = self._checked_manifest(release.version, existing._revision, index.releases)
            previous_path = self._checked_manifest(previous_name, previous._revision, index.releases)

            paths = {previous_path: previous_text, release_path: release_text}
            before = {path: path.read_bytes().decode("utf-8") for path in paths if path.is_file()}
            written = []
            releases = index.releases | {previous_name, release.version}
            try:
                for path, text in paths.items():
                    atomic_write_text(path, text, newline="\n")
                    written.append(path)
                if persistence is not None and releases != index.releases:
                    persistence.save(index.copy(update={"releases": releases}))
            except (Exception, KeyboardInterrupt):
                for path in reversed(written):
                    if path in before:
                        atomic_write_text(path, before[path], newline="\n")
                    else:
                        path.unlink(missing_ok=True)
                raise
            self.mod_pack.releases = releases
            release._revision = sha256(release_text.encode("utf-8")).digest()

    def get_release(self, release_name: str) -> GTNHRelease | None:
        if release_name in self.mod_pack.releases:
            return load_release(release_name)
        return None

    def delete_release(self, release_name: str, *, revision: bytes | None = None) -> None:
        """
        Delete a release's manifest and drop it from the modpack.

        The name is dropped whether or not the manifest could be read, so a corrupt or already
        deleted manifest doesn't leave behind an entry that can never be removed.

        :param release_name: name of the release to delete
        :param revision: reject deletion if the opened release has changed
        :return: None
        """
        if release_name in {DevRelease.DAILY.value, DevRelease.EXPERIMENTAL.value}:
            raise ValueError(f"Release {release_name!r} is required for rolling generation. Hide it instead of deleting it.")
        persistence = self.persistence
        with (
            self.catalog._write_lock() if self.catalog is not None else nullcontext(),
            persistence.lock() if persistence is not None else nullcontext(),
        ):
            original = persistence.load() if persistence is not None else self.mod_pack
            path = self._checked_manifest(release_name, revision, original.releases)
            dependants = []
            for other in sorted(RELEASE_MANIFEST_DIR.glob("*.json")):
                if other != path:
                    release = load_release(other.stem, other.parent)
                    if release is not None and release.last_version == release_name:
                        dependants.append(other.stem)
            if dependants:
                raise ValueError(f"Release {release_name!r} is the changelog baseline for: {', '.join(dependants)}. Hide it instead of deleting it.")
            releases = original.releases - {release_name}
            if persistence is not None:
                persistence.save(original.copy(update={"releases": releases}))
            try:
                path.unlink(missing_ok=True)
            except OSError:
                if persistence is not None:
                    try:
                        persistence.save(original)
                    except OSError as error:
                        raise ValueError(f"Could not restore the release index. The manifest is still at {path}: {error}") from error
                raise
            self.mod_pack.releases = releases
        log.info(f"Deleted Release `{Fore.GREEN}{release_name}{Fore.RESET}`")

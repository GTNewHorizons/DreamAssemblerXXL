from collections.abc import Awaitable, Callable

from daxxl.defs import DevRelease, Side
from daxxl.exceptions import NoModAssetFound, ReleaseNotFoundException
from daxxl.gtnh_logger import get_logger
from daxxl.models.artifact import GitHubOrigin
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_release import GTNHRelease, Selection
from daxxl.models.versionable import version_sort_key
from daxxl.services.release_service import ReleaseService
from daxxl.services.update_orchestrator import AssetUpdateFailure

log = get_logger(__name__)


class UpdateService:
    def __init__(
        self,
        assets: AvailableAssets,
        release_service: ReleaseService,
        update_all_callback: Callable[..., Awaitable[list[AssetUpdateFailure]]],
    ) -> None:
        self.assets = assets
        self.release_service = release_service
        self._update_all = update_all_callback

    async def update_release(
        self,
        version: str,
        existing_release: GTNHRelease,
        update_available: bool = True,
        overrides: dict[str, str] | None = None,
        exclude: set[str] | None = None,
        new_mods: set[str] | None = None,
        last_version: str | None = None,
        progress_callback: Callable[[float, str], None] | None = None,
        reset_progress_callback: Callable[[], None] | None = None,
        global_progress_callback: Callable[[str], None] | None = None,
    ) -> tuple[GTNHRelease, list[str]]:
        selected, errors = existing_release.selections(self.assets)
        if errors:
            raise NoModAssetFound("\n".join(errors))
        update_errors = []
        if update_available:
            update_errors = [
                message
                for _, message in await self._update_all(
                    progress_callback=progress_callback,
                    global_progress_callback=global_progress_callback,
                    release_version=version,
                )
            ]
            if reset_progress_callback:
                reset_progress_callback()
        if global_progress_callback:
            global_progress_callback(f"Updating `{version}` build")

        delta_progress = 100 / (1 + len(selected))
        if progress_callback:
            progress_callback(delta_progress, "Updating config to last version")
        mods = {}
        for mod_id, (mod, previous) in selected.items():
            side = previous.side or mod.side
            if side != Side.NONE:
                override = (overrides or {}).get(mod.name)
                latest = mod.latest_version
                if mod.auto_update is not None:
                    tracked_repo = mod.auto_update.repo.casefold()
                    previous_version = mod.get_version(previous.version)
                    eligible = [
                        candidate
                        for candidate in mod.versions
                        if isinstance(candidate.origin, GitHubOrigin)
                        and candidate.origin.repo.casefold() == tracked_repo
                        and (version != DevRelease.DAILY.value or not candidate.version_tag.endswith("-pre"))
                    ]
                    if previous_version is not None and (
                        not isinstance(previous_version.origin, GitHubOrigin) or previous_version.origin.repo.casefold() != tracked_repo
                    ):
                        latest = previous.version
                    else:
                        latest = max(eligible, key=version_sort_key).version_tag if eligible else previous.version
                tag = previous.version if mod.name in (exclude or ()) else (override or latest)
                if not mod.has_version(tag):
                    if override:
                        raise NoModAssetFound(f"{mod.name}: overridden tag {tag!r} not found")
                    log.warn(f"{mod.name}: tag {tag!r} unavailable; keeping {previous.version!r}")
                    tag = previous.version
                mods[mod_id] = Selection(version_tag=tag, side=side)
            if progress_callback:
                progress_callback(delta_progress, f"Updating {mod.name}")

        for mod_id, mod in self.assets.mods_by_id().items():
            if mod.name in (new_mods or ()) and mod.side != Side.NONE:
                mods[mod_id] = Selection(version_tag=mod.latest_version, side=mod.side)
        config = self.assets.config.latest_version
        if version in {DevRelease.DAILY.value, DevRelease.EXPERIMENTAL.value}:
            latest_config = self.assets.config.get_latest_version(exclude_pre=version == DevRelease.DAILY.value)
            if latest_config is None:
                raise NoModAssetFound(f"No eligible configuration for {version}")
            config = latest_config.version_tag
        return GTNHRelease(
            version=version,
            config=config,
            mods=mods,
            visible=existing_release.visible,
            last_version=last_version or existing_release.last_version,
        ), update_errors

    async def update_rolling_release(
        self,
        release_type: DevRelease,
        update_available: bool = True,
        progress_callback: Callable[[float, str], None] | None = None,
        reset_progress_callback: Callable[[], None] | None = None,
        global_progress_callback: Callable[[str], None] | None = None,
    ) -> tuple[GTNHRelease, list[str]]:
        release_name = release_type.value
        existing_release = self.release_service.get_release(release_name)
        if existing_release is None:
            raise ReleaseNotFoundException(f"{release_name.capitalize()} release not found")
        previous_release_name = f"previous_{release_name}"
        previous_release = self.release_service.get_release(previous_release_name)
        if previous_release is None:
            raise ReleaseNotFoundException(
                f"Cannot update {release_name}: snapshot {previous_release_name!r} is unavailable. "
                f"Restore releases/manifests/{previous_release_name}.json and its entry in gtnh-modpack.json before retrying."
            )
        release, update_errors = await self.update_release(
            release_name,
            existing_release=existing_release,
            update_available=update_available,
            progress_callback=progress_callback,
            reset_progress_callback=reset_progress_callback,
            global_progress_callback=global_progress_callback,
            last_version=previous_release_name,
        )
        self.release_service.rotate_release(release, existing_release, previous_release)
        return release, update_errors

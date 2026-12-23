from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from httpx import AsyncClient

from daxxl.app_context import AppContext
from daxxl.assembler.assembler_controller import ChangelogPublishError, ReleaseAssemblerController
from daxxl.assembler.platforms.curse import CurseAssembler, CurseForgePreflightError
from daxxl.defs import TECHNIC_JAVA_VERSION, Archive, Side
from daxxl.models.artifact import CurseForgeFile, CurseForgeOrigin, ModrinthFileReference, ModrinthOrigin
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_release import GTNHRelease, Selection, SelectionRef
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_version_info import ModVersionInfo
from daxxl.release_controller import BETA_RELEASE_ARCHIVES, FULL_RELEASE_ARCHIVES
from daxxl.services.artifact_service import platform_reference
from daxxl.services.download_service import ReleaseDownloadError

STABLE_TARGETS = tuple(target for target in FULL_RELEASE_ARCHIVES if target[1] != Archive.MODRINTH)
PRESETS = {"Stable": STABLE_TARGETS, "Beta/RC": tuple(BETA_RELEASE_ARCHIVES)}
TARGETS = (*STABLE_TARGETS, (Side.CLIENT_JAVA9, Archive.ZIP))
PREPARE_CACHE_LABEL = "Prepare release cache"


def missing_platform_file(version: GTNHVersion | None) -> bool:
    if version is None:
        return False
    for platform in version.required_mirrors:
        reference = platform_reference(version, platform)
        if isinstance(reference, (CurseForgeFile, CurseForgeOrigin)) and reference.project_id and reference.file_id:
            continue
        if isinstance(reference, (ModrinthFileReference, ModrinthOrigin)) and reference.project_id and reference.version_id and reference.filename:
            continue
        return True
    return False


@dataclass
class ReleaseDraft:
    baseline: GTNHRelease
    value: GTNHRelease
    saved: bool = True
    revision: bytes = b""

    @classmethod
    def open(cls, release: GTNHRelease, assets: AvailableAssets, *, name: str | None = None):
        manifest, errors = release.as_v2(assets)
        baseline = release.copy(deep=True) if errors else GTNHRelease.parse_obj(manifest.dict(exclude={"schema_version"}))
        if errors and baseline.mods is None:
            resolved, _ = release.resolve_selections(assets)
            for mod, info in resolved.values():
                section = baseline.github_mods if mod.is_github() else baseline.external_mods
                section[mod.name] = info
        draft = baseline.copy(deep=True)
        if name is not None:
            draft.version, draft.last_version, draft.visible = name, None, True
        return cls(baseline, draft, saved=name is None, revision=release._revision)

    @property
    def dirty(self) -> bool:
        return not self.saved or self.baseline != self.value

    def remove(self, reference: SelectionRef) -> None:
        section, key = reference
        selections = getattr(self.value, section)
        if selections is not None:
            selections.pop(key, None)

    def select(self, mod_id: str, tag: str, side: Side, assets: AvailableAssets, *, replace: SelectionRef | None = None) -> None:
        if replace is not None:
            resolved, unresolved = self.value.resolve_selections(assets)
            if replace not in unresolved or mod_id in resolved or side == Side.NONE:
                raise ValueError("Choose an unselected mod and an included side to replace the unresolved selection")

        mod = assets.mods_by_id().get(mod_id)
        if side != Side.NONE and (mod is None or not mod.has_version(tag)):
            raise ValueError("Choose an existing version for the selected mod")
        if self.value.mods is not None:
            if side == Side.NONE:
                self.remove(("mods", mod_id))
            else:
                self.value.mods[mod_id] = Selection(version_tag=tag, side=side)
        elif mod is None:
            raise ValueError(f"Catalog ID {mod_id!r} was not found")
        else:
            section = "github_mods" if mod.is_github() else "external_mods"
            if side == Side.NONE:
                self.remove((section, mod.name))
            else:
                getattr(self.value, section)[mod.name] = ModVersionInfo(version=tag, side=side)
        if replace is not None:
            self.remove(replace)

    def repair_changes(self, assets: AvailableAssets) -> list[str]:
        before, missing_before = self.baseline.resolve_selections(assets)
        after, missing_after = self.value.resolve_selections(assets)
        removed = missing_before.keys() - missing_after.keys()
        changes = [f"Removed unresolved reference: {section} / {key} ({missing_before[section, key].version})" for section, key in sorted(removed)]
        # The comparison suppresses IDs whose legacy reference could not be resolved.
        for mod_id in sorted(after.keys() - before.keys()):
            mod, info = after[mod_id]
            if any(section != "mods" and key == mod.name for section, key in removed) and info.side != Side.NONE and mod.has_version(info.version):
                changes.append(f"Selected replacement: {mod.name} [{mod_id}] ({info.version} · {(info.side or mod.side).value})")
        for mod_id, (mod, old) in before.items():
            if old.side == Side.NONE or mod.has_version(old.version):
                continue
            if mod_id not in after:
                changes.append(f"Removed selection with missing tag: {mod.name} ({old.version})")
            elif (new := after[mod_id][1]).version != old.version and mod.has_version(new.version):
                changes.append(f"Replaced missing tag: {mod.name} ({old.version} → {new.version} · {new.side.value if new.side else '—'})")
        return changes

    def discard(self) -> None:
        self.value = self.baseline.copy(deep=True)

    def save(self, context: AppContext) -> None:
        self.value.validate_release(context.assets)
        manifest, _ = self.value.as_v2(context.assets)
        release = GTNHRelease.parse_obj(manifest.dict(exclude={"schema_version"}) | {"last_updated": datetime.now(UTC)})
        if not context.release_service.add_release(
            release,
            update=self.saved,
            revision=self.revision if self.saved else None,
            source=(self.baseline.version, self.revision) if not self.saved else None,
        ):
            raise ValueError(f"Could not save release {release.version!r}")
        self.saved = True
        self.revision = release._revision
        self.value = release
        self.baseline = release.copy(deep=True)


def saved_release(context: AppContext, name: str, *, revision: bytes | None = None, expected_selections: dict[str, Selection] | None = None) -> GTNHRelease:
    release = context.release_service.get_release(name)
    if revision is not None and (release is None or release._revision != revision):
        raise ValueError(f"Release {name!r} changed or was deleted on disk. Use Open release to reload it.")
    if release is None:
        raise ValueError(f"Saved release {name!r} could not be loaded")
    if release.mods is None and expected_selections is not None and release.as_v2(context.assets)[0].mods != expected_selections:
        raise ValueError(f"Catalog changes altered the selections for {name!r}. Reopen the workspace and review the release before continuing.")
    return release


def target_label(target: tuple[Side, Archive], *, compact: bool = False) -> str:
    side, archive = target
    if archive == Archive.TECHNIC:
        return f"Technic · Java {TECHNIC_JAVA_VERSION}"
    label = side.archive_name().replace("_", " ")
    if compact:
        label = label.replace("Java ", "")
        if archive != Archive.ZIP:
            label = label.removeprefix("Client ")
    return f"{archive.value} · {label}"


@dataclass
class BuildResults:
    files: list[Path] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    blockers: list[tuple[tuple[str, str], str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def run_build(
    name: str,
    targets: tuple[tuple[Side, Archive], ...],
    log: Callable[[str], None],
    *,
    revision: bytes,
    expected_selections: dict[str, Selection],
    previous_revision: bytes | None = None,
    confirm_legacy_cache: Callable[[str], Awaitable[bool]] | None = None,
) -> BuildResults:
    async with AsyncClient(http2=True) as client:
        context = AppContext(client)
        context.downloader.warning_callback = log
        context.downloader.confirm_legacy_cache = confirm_legacy_cache
        release = saved_release(context, name, revision=revision, expected_selections=expected_selections)
        log(f"{name}: verify the saved manifest")
        release.validate_release(context.assets)
        if not targets:
            log(f"{name}: verify and cache assets for all included sides")
            try:
                await context.downloader.download_release(release, include_curseforge_zip=False)
            except ReleaseDownloadError as error:
                return BuildResults(failures=[f"{PREPARE_CACHE_LABEL}: {error}"], blockers=list(error.blockers.items()))
            return BuildResults()
        return await build_targets(context, release, targets, log, previous_revision=previous_revision)


async def build_targets(
    context: AppContext,
    release: GTNHRelease,
    targets: tuple[tuple[Side, Archive], ...],
    log: Callable[[str], None],
    *,
    previous_revision: bytes | None = None,
) -> BuildResults:
    result = BuildResults()
    assembler = ReleaseAssemblerController(context, release, previous_revision=previous_revision)
    platforms = {
        Archive.ZIP: (assembler.zip_assembler, assembler.assemble_zip),
        Archive.PRISM: (assembler.prism_assembler, assembler.assemble_prism),
        Archive.CURSEFORGE: (assembler.curse_assembler, assembler.assemble_curse),
        Archive.MOBILE: (assembler.mobile_assembler, assembler.assemble_mobile),
        Archive.TECHNIC: (assembler.technic_assembler, assembler.assemble_technic),
    }
    cached: set[Side] = set()
    cached_extras: set[tuple[Side, str]] = set()
    translations_cached = False
    for target in targets:
        side, archive = target
        label = target_label(target)
        needed = (Side.CLIENT_JAVA9 if archive == Archive.TECHNIC else side).valid_mod_sides()
        needs_curseforge_zip = archive == Archive.CURSEFORGE
        extras = {
            Archive.CURSEFORGE: ("-curse.zip",),
            Archive.PRISM: ("multimc.zip",),
            Archive.ZIP: ("forgePatches.jar",) if side.is_server() else (),
        }.get(archive, ())
        needed_extras = {(mod_side, extra) for mod_side in needed for extra in extras}
        needs_translations = side.is_client()
        try:
            if not needed <= cached or not needed_extras <= cached_extras or (needs_translations and not translations_cached):
                log(f"{label}: verify JARs and prepare cache")
                await context.downloader.download_release(
                    release,
                    mod_sides=needed,
                    ignore_translations=not needs_translations,
                    refresh_translations=not translations_cached,
                    include_curseforge_zip=needs_curseforge_zip,
                    lwjgl_assets=extras,
                )
                cached.update(needed)
                cached_extras.update(needed_extras)
                translations_cached |= needs_translations
            platform, assemble = platforms[archive]
            log(f"{label}: {'check platform files and assemble' if archive == Archive.CURSEFORGE else 'assemble'}")
            try:
                await assemble(side)
            except ChangelogPublishError as error:
                warning = f"{label}: {error}"
                result.warnings.append(warning)
                log(f"Warning: {warning}")
            path = platform.get_archive_path(side)
            result.files.append(path)
            log(f"Created {path}")
        except Exception as error:
            if isinstance(error, (CurseForgePreflightError, ReleaseDownloadError)):
                result.blockers.extend((selection, f"{label}: {message}") for selection, message in error.blockers.items())
            failure = f"{label}: {error}"
            if needs_curseforge_zip and isinstance(error, ReleaseDownloadError):
                try:
                    await CurseAssembler(context, release).preflight(side, verify_overrides=False, verified_hashes=error.verified_hashes)
                except CurseForgePreflightError as diagnostic_error:
                    result.blockers.extend((selection, f"{label}: {message}") for selection, message in diagnostic_error.blockers.items())
                    failure += f"\n{diagnostic_error}"
                except Exception as diagnostic_error:
                    failure += f"\nCould not complete the CurseForge preflight: {diagnostic_error}"
            result.failures.append(failure)
            log(f"Failed: {failure}")
    return result

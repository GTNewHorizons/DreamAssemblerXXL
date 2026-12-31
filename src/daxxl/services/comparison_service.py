from collections import defaultdict

from daxxl.assembler.changelog import ChangelogCollection, ChangelogEntry
from daxxl.defs import Side
from daxxl.gtnh_logger import get_logger
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_release import GTNHRelease
from daxxl.models.mod_version_info import ModVersionInfo
from daxxl.models.versionable import version_is_older

log = get_logger(__name__)


class ComparisonService:
    def __init__(self, assets: AvailableAssets) -> None:
        self.assets = assets

    def _compare(self, release: GTNHRelease, previous: GTNHRelease | None):
        current, errors = release.selections(self.assets)
        baseline, old_errors = previous.selections(self.assets) if previous else ({}, [])
        errors.extend(old_errors)
        excluded = set()
        by_id = self.assets.mods_by_id()
        names = {mod.name: key for key, mod in by_id.items()}
        for manifest in (release, previous):
            if manifest and manifest.mods is None:
                resolved, _ = manifest.selections(self.assets)
                for section in (manifest.github_mods, manifest.external_mods):
                    for name in section:
                        if name in names and names[name] not in resolved:
                            excluded.add(names[name])
        for selections in (current, baseline):
            for key, (mod, selection) in list(selections.items()):
                if selection.side == Side.NONE:
                    del selections[key]
                elif not mod.has_version(selection.version):
                    excluded.add(key)
                    errors.append(f"{mod.name}: tag {selection.version!r} not found")
        for key in excluded:
            current.pop(key, None)
            baseline.pop(key, None)
        return current, baseline, errors

    def get_removed_mods(self, release: GTNHRelease, previous_release: GTNHRelease) -> set[str]:
        current, baseline, _ = self._compare(release, previous_release)
        return {baseline[key][0].name for key in baseline.keys() - current.keys()}

    def get_new_mods(self, release: GTNHRelease, previous_release: GTNHRelease) -> set[str]:
        current, baseline, _ = self._compare(release, previous_release)
        return {current[key][0].name for key in current.keys() - baseline.keys()}

    def get_changed_mods(self, release: GTNHRelease, previous_release: GTNHRelease) -> set[str]:
        current, baseline, _ = self._compare(release, previous_release)
        return {current[key][0].name for key in current.keys() & baseline.keys() if current[key][1].version != baseline[key][1].version}

    def describe_changes(self, release: GTNHRelease, previous: GTNHRelease) -> list[str]:
        def label(info: ModVersionInfo) -> str:
            return f"{info.version} · {info.side.value}" if info.side else info.version

        current, baseline, errors = self._compare(release, previous)
        changes = [f"Unresolved: {error}" for error in sorted(set(errors))]
        if release.config != previous.config:
            changes.append(f"Config: {previous.config} → {release.config}")
        if release.visible != previous.visible:
            changes.append(f"Visibility: {'shown' if release.visible else 'hidden'}")
        for key in sorted(current.keys() | baseline.keys(), key=lambda key: (current.get(key) or baseline[key])[0].name.casefold()):
            if key not in baseline:
                mod, info = current[key]
                changes.append(f"Added: {mod.name} ({label(info)})")
            elif key not in current:
                mod, info = baseline[key]
                changes.append(f"Removed: {mod.name} ({label(info)})")
            elif (before := baseline[key][1]) != (after := current[key][1]):
                changes.append(f"Changed: {current[key][0].name} ({label(before)} → {label(after)})")
        return changes

    def generate_changelog(self, release: GTNHRelease, previous_release: GTNHRelease | None = None) -> dict[str, list[str]]:
        current, baseline, errors = self._compare(release, previous_release)
        changelog: dict[str, list[str]] = defaultdict(list)
        if errors:
            changelog["unresolved"] = ["# Unresolved mod selections", *(f"> * {error}" for error in sorted(set(errors)))]
        contributors: set[str] = set()
        if previous_release is not None:
            new = sorted(current[key][0].name for key in current.keys() - baseline.keys())
            removed = sorted(baseline[key][0].name for key in baseline.keys() - current.keys())
            if new:
                changelog["new_mods"] = ["# New Mods:", *(f"> * {name}" for name in new)]
            if removed:
                changelog["removed_mods"] = ["# Mods Removed:", *(f"> * {name}" for name in removed)]

        for key, (mod, new_version) in sorted(current.items(), key=lambda entry: entry[1][0].name):
            old_version = baseline[key][1] if key in baseline else None
            if old_version == new_version:
                continue
            versions = mod.get_versions(left=old_version.version if old_version else None, right=new_version.version)
            entries = [ChangelogEntry(version=v.version_tag, changelog_str=v.changelog, prerelease=v.prerelease) for v in versions]
            if old_version is not None and version_is_older(new_version.version, old_version.version):
                # A rollback must not present the older release's notes as newly applied changes.
                entries = [ChangelogEntry(version=tag, changelog_str=None, prerelease=False) for tag in (old_version.version, new_version.version)]
            if not entries:
                continue
            mod_changelog = ChangelogCollection(
                pack_release_version=release.version,
                mod_name=mod.name,
                changelog_entries=entries,
                oldest_side=old_version.side if old_version else None,
                newest_side=new_version.side or mod.side,
                new_mod=old_version is None,
            )
            changelog[mod.name].append(mod_changelog.generate_mod_changelog())
            contributors |= mod_changelog.contributors

        if contributors:
            changelog["credits"] = [
                "# Credits",
                f"Special thanks to {', '.join(sorted(contributors, key=str.casefold))}, "
                "for their code contributions listed above, and to everyone else who helped, "
                "including all of our beta testers! <3",
            ]
        return changelog

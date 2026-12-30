import json
import re
from hashlib import sha256
from pathlib import Path
from typing import Any

import orjson
from pydantic import ValidationError

from daxxl.defs import UNKNOWN_VERSION, DevRelease
from daxxl.models.artifact import ExternalMirror
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.models.versionable import version_sort_key
from daxxl.utils import atomic_write_text, file_write_lock

JsonObject = dict[str, Any]
SCHEMA_VERSION = 1
CURRENT_SCHEMA_VERSION = 2
BUILD_METADATA_DIR = "automated-builds-metadata"
STATE_FIELDS = {"latest_version", "needs_attention", "private", "license", "repo_url", "maven"}
V2_STATE_FIELDS = {"latest_version", "needs_attention", "private"}
V1_MOD_FIELDS = {"source", "project_id", "disabled", "slug"}
V1_VERSION_FIELDS = {"download_url", "browser_download_url", "curse_file", "modrinth_file"}
SENTINELS = {UNKNOWN_VERSION, "", "0.0.0-pre"}
RESERVED = {"con", "prn", "aux", "nul", *(f"{prefix}{n}" for prefix in ("com", "lpt") for n in range(10))}
ID_OVERRIDES = {
    "Mobs Info": "mobs-info-curse",
    "Mobs-Info": "mobs-info-github",
    "Salis Arcana": "salis-arcana-curse",
    "Salis-Arcana": "salis-arcana-github",
}
CHANNELS = (DevRelease.DAILY, DevRelease.EXPERIMENTAL)


class CatalogWriteError(OSError):
    def __init__(self, message: str, *, changes_saved: bool | None, changed_paths: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.changes_saved = changes_saved
        self.changed_paths = changed_paths


def checked_id(mod_id: str) -> str:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", mod_id) or mod_id in RESERVED:
        raise ValueError(f"Invalid catalog ID: {mod_id!r}")
    return mod_id


def catalog_id(name: str) -> str:
    return checked_id(ID_OVERRIDES.get(name, re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")))


def unique_keys(pairs: list[tuple[str, Any]]) -> JsonObject:
    result: JsonObject = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key {key!r}")
        result[key] = value
    return result


def parse_object(data: bytes, location: str) -> JsonObject:
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
    except ValueError as error:
        raise ValueError(f"{location}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{location}: expected a JSON object")
    return value


def read_object(path: Path) -> JsonObject:
    return parse_object(path.read_bytes(), str(path))


def json_text(value: JsonObject, *, compact: bool = False) -> str:
    options = orjson.OPT_SORT_KEYS | orjson.OPT_APPEND_NEWLINE
    if not compact:
        options |= orjson.OPT_INDENT_2
    return orjson.dumps(value, option=options).decode()


def write_if_changed(path: Path, text: str) -> None:
    if not path.exists() or path.read_bytes() != text.encode("utf-8"):
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, text, newline="\n")


def read_history(path: Path) -> list[JsonObject]:
    return [parse_object(line, f"{path}:{number}") for number, line in enumerate(path.read_bytes().splitlines(), 1)]


def write_history(path: Path, history: list[JsonObject]) -> None:
    write_if_changed(path, "".join(json_text(entry, compact=True) for entry in history))


def asset_document(assets: AvailableAssets) -> JsonObject:
    return orjson.loads(assets.json(by_alias=True, exclude={"_modmap"}, exclude_unset=True))


def mod_document(mod: GTNHModInfo) -> JsonObject:
    return orjson.loads(mod.json(by_alias=True, exclude_unset=True))


def normalize_v2_mod(mod: JsonObject) -> None:
    for field in V1_MOD_FIELDS:
        mod.pop(field, None)
    mod.setdefault("auto_update", None)
    mod.setdefault("expected_mirror_platforms", [])
    for row in mod.setdefault("versions", []):
        for field in V1_VERSION_FIELDS:
            row.pop(field, None)
        row.setdefault("sha256", None)
        row.setdefault("required_mirrors", [])
        row.setdefault("platform_files", {})


def parse_mod(data: JsonObject, recorded: JsonObject | None = None) -> GTNHModInfo:
    try:
        return GTNHModInfo.parse_obj(data)
    except ValidationError as error:
        previous = {row["version_tag"]: row.get("external_mirror") for row in (recorded or {}).get("versions", [])}
        versions = [row.copy() for row in data.get("versions", [])]
        for issue in error.errors():
            path = issue["loc"]
            if len(path) != 4 or path[0] != "versions" or path[2:] != ("external_mirror", "url") or issue["type"] != "value_error":
                raise
            if not isinstance(path[1], int):
                raise
            row = versions[path[1]]
            mirror = row["external_mirror"]
            if mirror != previous.get(row["version_tag"]):
                raise
            # Preserve only an unchanged stored URL; every other field was validated above.
            row["external_mirror"] = ExternalMirror.construct(**mirror)
        return GTNHModInfo.parse_obj(data | {"versions": versions})


def validated_assets(data: JsonObject, location: Path, *, recorded: JsonObject | None = None) -> AvailableAssets:
    try:
        assets = AvailableAssets.parse_obj(data)
    except ValidationError:
        if recorded is None:
            raise
        previous = {mod["name"]: mod for mod in recorded["mods"]}
        assets = AvailableAssets.parse_obj(data | {"mods": [parse_mod(mod, previous.get(mod["name"])) for mod in data["mods"]]})
    if json_text(asset_document(assets), compact=True) != json_text(data, compact=True):
        raise ValueError(f"{location}: catalog fields would not round-trip")
    return assets


def validate_latest(state: JsonObject, history: list[JsonObject], path: Path) -> None:
    latest = state.get("latest_version")
    if not isinstance(latest, str):
        raise ValueError(f"{path}: invalid latest_version {latest!r}")
    if latest not in SENTINELS and not any(entry["version_tag"] == latest for entry in history):
        raise ValueError(f"{path}: latest_version {latest!r} is not in the history")


def validate_mirror_platforms(value: Any, location: str) -> None:
    if not isinstance(value, list) or any(platform not in ("curseforge", "modrinth") for platform in value) or len(value) != len(set(value)):
        raise ValueError(f"{location}: expected a list of distinct mirror platforms")


def validate_v2_mod(mod: JsonObject, history: list[JsonObject], path: Path) -> None:
    if set(mod) & V1_MOD_FIELDS or "auto_update" not in mod or "expected_mirror_platforms" not in mod:
        raise ValueError(f"{path}: invalid V2 mod fields")
    validate_mirror_platforms(mod["expected_mirror_platforms"], f"{path}: expected_mirror_platforms")
    seen = set()
    for row in history:
        tag = row["version_tag"]
        location = f"{path}: tag {tag!r}"
        if not tag.strip():
            raise ValueError(f"{location}: version_tag must not be blank")
        if tag in seen:
            raise ValueError(f"{path}: duplicate V2 tag {tag!r}")
        seen.add(tag)
        if set(row) & V1_VERSION_FIELDS or not {"origin", "sha256", "required_mirrors", "platform_files"} <= row.keys() or not isinstance(row["origin"], dict):
            raise ValueError(f"{path}: invalid V2 fields for tag {tag!r}")
        validate_mirror_platforms(row["required_mirrors"], f"{location}: required_mirrors")
        digests = row["origin"].get("digests", {})
        if not isinstance(digests, dict):
            raise ValueError(f"{location}: origin digests must be an object")
        if (digest := digests.get("sha256")) is not None and row["sha256"] not in (None, digest):
            raise ValueError(f"{location}: SHA-256 conflicts with the origin digest")


class CatalogStore:
    def __init__(self, root: Path) -> None:
        self.directory = root / "catalog"

    @property
    def schema_path(self) -> Path:
        return self.directory / "format.json"

    def schema(self) -> JsonObject:
        schema = read_object(self.schema_path)
        version = schema.get("schema_version")
        if type(version) is not int or version not in {SCHEMA_VERSION, CURRENT_SCHEMA_VERSION}:
            raise ValueError(f"{self.schema_path}: unsupported catalog schema {version!r}")
        leading = schema.get("leading_mods", [])
        if not isinstance(leading, list) or not all(isinstance(entry, str) for entry in leading) or len(set(leading)) != len(leading):
            raise ValueError(f"{self.schema_path}: invalid mod order")
        return schema

    def paths(self, mod_id: str) -> tuple[Path, Path, Path]:
        checked_id(mod_id)
        return (
            self.directory / "mods" / f"{mod_id}.json",
            self.directory / "versions" / f"{mod_id}.jsonl",
            self.directory / "state" / f"{mod_id}.json",
        )

    def ids(self) -> set[str]:
        entries = [
            {checked_id(path.stem) for path in (self.directory / folder).glob(pattern)}
            for folder, pattern in (("mods", "*.json"), ("versions", "*.jsonl"), ("state", "*.json"))
        ]
        if not entries[0] == entries[1] == entries[2]:
            missing = set.union(*entries) - set.intersection(*entries)
            raise ValueError(f"{self.directory}: incomplete catalog entries: {', '.join(sorted(missing))}")
        return entries[0]

    def read_mod(self, mod_id: str, schema_version: int = SCHEMA_VERSION) -> JsonObject:
        mod_path, history_path, state_path = self.paths(mod_id)
        mod, state, history = read_object(mod_path), read_object(state_path), read_history(history_path)
        state_fields = V2_STATE_FIELDS if schema_version == CURRENT_SCHEMA_VERSION else STATE_FIELDS
        if set(mod) & (state_fields | {"versions"}) or set(state) - state_fields:
            raise ValueError(f"{mod_path}: fields are not in the correct catalog files")
        if not isinstance(mod.get("name"), str):
            raise ValueError(f"{mod_path}: missing or invalid name")
        if any(not isinstance(entry.get("version_tag"), str) for entry in history):
            raise ValueError(f"{history_path}: invalid version_tag")
        validate_latest(state, history, state_path)
        if schema_version == CURRENT_SCHEMA_VERSION:
            validate_v2_mod(mod, history, mod_path)
        return {**mod, **state, "versions": history}

    def document(self) -> JsonObject:
        schema = self.schema()
        leading = schema.get("leading_mods", [])
        records = {mod_id: self.read_mod(mod_id, schema["schema_version"]) for mod_id in sorted(self.ids())}
        names = [mod["name"] for mod in records.values()]
        if len(set(names)) != len(names):
            raise ValueError(f"{self.directory}: duplicate mod names")
        mods = [records.pop(mod_id) for mod_id in leading if mod_id in records]
        mods.extend(sorted(records.values(), key=lambda mod: mod["name"].lower()))
        return {
            "config": read_object(self.directory / "config.json"),
            "translations": read_object(self.directory / "translations.json"),
            "mods": mods,
        }

    def load(self) -> AvailableAssets:
        v2 = self.schema()["schema_version"] == CURRENT_SCHEMA_VERSION
        revision = self._revisions() if v2 else None
        document = self.document()
        assets = validated_assets(document, self.directory, recorded=document)
        if v2:
            ids = {read_object(self.paths(mod_id)[0])["name"]: mod_id for mod_id in self.ids()}
            for mod in assets.mods:
                mod._catalog_id = ids[mod.name]
            if self._revisions() != revision:
                raise ValueError("The catalog changed while loading. Reload it before continuing.")
            assets._catalog_revision = revision
        return assets

    def _revisions(self, paths: tuple[Path, ...] | None = None) -> dict[str, bytes]:
        if paths is None:
            paths = tuple(self.directory / name for name in ("format.json", "config.json", "translations.json"))
            paths += tuple(path for mod_id in self.ids() for path in self.paths(mod_id))
        return {path.relative_to(self.directory).as_posix(): sha256(path.read_bytes()).digest() for path in paths if path.exists()}

    def _write_lock(self):
        return file_write_lock(self.directory.parent / "cache" / "catalog.lock")

    def save(self, assets: AvailableAssets) -> None:
        expected = assets._catalog_revision.copy() if assets._catalog_revision is not None else None
        document = asset_document(assets)
        v2 = self.schema()["schema_version"] == CURRENT_SCHEMA_VERSION
        if v2:
            for mod in document["mods"]:
                normalize_v2_mod(mod)
        with self._write_lock():
            current = self._revisions()
            if v2:
                if current != expected and (expected is not None or current.keys() - {"format.json"}):
                    raise ValueError("The catalog changed on disk. Reload it before saving the full catalog.")
            try:
                self.write_document(document, {mod.name: mod._catalog_id for mod in assets.mods if mod._catalog_id is not None})
            except (ValueError, OSError) as error:
                changed_paths = ()
                try:
                    after = self._revisions()
                    changed_paths = tuple(sorted(path for path in current.keys() | after.keys() if current.get(path) != after.get(path)))
                    changed = bool(changed_paths)
                except (ValueError, OSError):
                    changed = None
                if changed is not False:
                    raise CatalogWriteError(str(error), changes_saved=changed, changed_paths=changed_paths) from error
                raise
            if v2:
                assets._catalog_revision = self._revisions()

    def save_mod(self, mod: GTNHModInfo, *, original: GTNHModInfo | None = None, assets: AvailableAssets | None = None) -> None:
        mod_id = mod._catalog_id or catalog_id(mod.name)
        paths = self.paths(mod_id)
        entry = mod_document(mod)
        normalize_v2_mod(entry)
        parsed = parse_mod(entry, mod_document(original) if original is not None else None)
        if json_text(mod_document(parsed), compact=True) != json_text(entry, compact=True):
            raise ValueError(f"{paths[0]}: catalog fields would not round-trip")
        metadata, history, state = self._mod_parts(mod_id, entry, CURRENT_SCHEMA_VERSION)

        with self._write_lock():
            if self.schema()["schema_version"] != CURRENT_SCHEMA_VERSION:
                raise ValueError("Editing a single mod requires a V2 catalog")
            if original is None:
                ids = self.ids()
                if mod_id in ids or any(read_object(self.paths(key)[0])["name"] == mod.name for key in ids):
                    raise ValueError(f"Catalog ID collision for {mod.name!r}: {mod_id}")
            else:
                expected = mod_document(original)
                normalize_v2_mod(expected)
                try:
                    current = self.read_mod(mod_id, CURRENT_SCHEMA_VERSION)
                except FileNotFoundError:
                    current = None
                if original.name != mod.name or current != expected:
                    raise ValueError(f"Catalog record {mod_id!r} changed on disk. Reopen the workspace before editing it again.")
            self._write_mod(mod_id, metadata, history, state, exists=original is not None)
            if assets is not None and assets._catalog_revision is not None:
                assets._catalog_revision = assets._catalog_revision | self._revisions(paths)

    def _mod_parts(self, mod_id: str, entry: JsonObject, schema_version: int) -> tuple[JsonObject, list[JsonObject], JsonObject]:
        state_fields = V2_STATE_FIELDS if schema_version == CURRENT_SCHEMA_VERSION else STATE_FIELDS
        metadata = {key: value for key, value in entry.items() if key not in state_fields and key != "versions"}
        state = {key: value for key, value in entry.items() if key in state_fields}
        history = entry.get("versions", [])
        mod_path, _, state_path = self.paths(mod_id)
        validate_latest(state, history, state_path)
        if schema_version == CURRENT_SCHEMA_VERSION:
            validate_v2_mod(metadata, history, mod_path)
        return metadata, history, state

    def _write_mod(self, mod_id: str, metadata: JsonObject, history: list[JsonObject], state: JsonObject, *, exists: bool) -> None:
        schema_version = self.schema()["schema_version"]
        before = self._mod_parts(mod_id, self.read_mod(mod_id, schema_version), schema_version) if exists else None
        try:
            self._replace_mod(mod_id, metadata, history, state, exists=exists)
        except (OSError, KeyboardInterrupt):
            if before is not None:
                # Restore through the same pointer-safe ordering, without deriving a new latest tag.
                self._replace_mod(mod_id, *before, exists=True)
            else:
                for path in self.paths(mod_id):
                    path.unlink(missing_ok=True)
            raise

    def _replace_mod(self, mod_id: str, metadata: JsonObject, history: list[JsonObject], state: JsonObject, *, exists: bool) -> None:
        mod_path, history_path, state_path = self.paths(mod_id)
        if exists:
            before = read_object(state_path)["latest_version"]
            after = state["latest_version"]
            if before not in SENTINELS and before != after and not any(entry["version_tag"] == before for entry in history):
                old = read_history(history_path)
                validate_latest({"latest_version": before}, old, state_path)
                if after not in SENTINELS and not any(entry["version_tag"] == after for entry in old):
                    # Both tags must resolve until the new pointer is written.
                    replacement = next(entry for entry in history if entry["version_tag"] == after)
                    write_history(history_path, sorted([*old, replacement], key=lambda entry: version_sort_key(GTNHVersion.parse_obj(entry))))
                write_if_changed(state_path, json_text(state))
        write_history(history_path, history)
        write_if_changed(state_path, json_text(state))
        write_if_changed(mod_path, json_text(metadata))

    def write_document(self, data: JsonObject, ids: dict[str, str] | None = None) -> None:
        schema_version = self.schema()["schema_version"]
        if schema_version == CURRENT_SCHEMA_VERSION:
            try:
                validated_assets(data, self.directory)
            except ValidationError:
                recorded = {"mods": [self.read_mod(mod_id, schema_version) for mod_id in self.ids()]}
                validated_assets(data, self.directory, recorded=recorded)
        ids = ids or {}
        existing = {mod_id: read_object(self.paths(mod_id)[0])["name"] for mod_id in self.ids()}
        names = {name: mod_id for mod_id, name in existing.items()}
        plan = {}
        for entry in data["mods"]:
            name = entry["name"]
            mod_id = names.get(name) or ids.get(name) or catalog_id(name)
            if mod_id in plan or existing.get(mod_id, name) != name:
                raise ValueError(f"Catalog ID collision for {name!r}: {mod_id}")
            plan[mod_id] = self._mod_parts(mod_id, entry, schema_version)

        removed_ids = existing.keys() - plan.keys()
        if removed_ids:
            from daxxl.models.gtnh_release import load_release

            removed_names = {existing[mod_id] for mod_id in removed_ids}
            dependants = []
            for path in sorted((self.directory.parent / "releases" / "manifests").glob("*.json")):
                release = load_release(path.stem, path.parent)
                if release is not None and (
                    removed_ids.intersection(release.mods or {}) or removed_names.intersection(release.github_mods.keys() | release.external_mods.keys())
                ):
                    dependants.append(path.stem)
            if dependants:
                raise ValueError(f"Cannot delete mods referenced by releases: {', '.join(dependants)}. Remove their references first.")

        for mod_id, (metadata, history, state) in plan.items():
            self._write_mod(mod_id, metadata, history, state, exists=mod_id in existing)

        removed = {path: path.read_text(encoding="utf-8") for mod_id in existing.keys() - plan.keys() for path in self.paths(mod_id)}
        deleted = []
        try:
            for path in removed:
                path.unlink()
                deleted.append(path)
        except OSError:
            for path in deleted:
                write_if_changed(path, removed[path])
            raise

        for name in ("config", "translations"):
            write_if_changed(self.directory / f"{name}.json", json_text(data[name]))


def counter_path(root: Path, channel: DevRelease) -> Path:
    if channel not in CHANNELS:
        raise NotImplementedError(f"{channel} dev release is not supported")
    return root / BUILD_METADATA_DIR / f"{channel.value}.json"


def read_counter(root: Path, channel: DevRelease) -> dict[str, int]:
    path = counter_path(root, channel)
    state = read_object(path)
    if set(state) != {"latest", "latest_successful"} or any(type(number) is not int or number < 0 for number in state.values()):
        raise ValueError(f"{path}: invalid build counters")
    return state

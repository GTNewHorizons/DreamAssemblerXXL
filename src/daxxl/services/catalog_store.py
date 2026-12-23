import json
import re
from pathlib import Path
from typing import Any

import orjson

from daxxl.defs import UNKNOWN_VERSION, DevRelease
from daxxl.models.available_assets import AvailableAssets
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.versionable import version_sort_key
from daxxl.utils import atomic_write_text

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


def validated_assets(data: JsonObject, location: Path) -> AvailableAssets:
    assets = AvailableAssets.parse_obj(data)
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
        assets = validated_assets(self.document(), self.directory)
        if self.schema()["schema_version"] == CURRENT_SCHEMA_VERSION:
            ids = {read_object(self.paths(mod_id)[0])["name"]: mod_id for mod_id in self.ids()}
            for mod in assets.mods:
                mod._catalog_id = ids[mod.name]
        return assets

    def save(self, assets: AvailableAssets) -> None:
        document = asset_document(assets)
        if self.schema()["schema_version"] == CURRENT_SCHEMA_VERSION:
            for mod in document["mods"]:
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
        self.write_document(document, {mod.name: mod._catalog_id for mod in assets.mods if mod._catalog_id is not None})

    def write_document(self, data: JsonObject, ids: dict[str, str] | None = None) -> None:
        schema_version = self.schema()["schema_version"]
        if schema_version == CURRENT_SCHEMA_VERSION:
            validated_assets(data, self.directory)
        state_fields = V2_STATE_FIELDS if schema_version == CURRENT_SCHEMA_VERSION else STATE_FIELDS
        ids = ids or {}
        existing = {mod_id: read_object(self.paths(mod_id)[0])["name"] for mod_id in self.ids()}
        names = {name: mod_id for mod_id, name in existing.items()}
        plan = {}
        for entry in data["mods"]:
            name = entry["name"]
            mod_id = names.get(name) or ids.get(name) or catalog_id(name)
            if mod_id in plan or existing.get(mod_id, name) != name:
                raise ValueError(f"Catalog ID collision for {name!r}: {mod_id}")
            metadata = {key: value for key, value in entry.items() if key not in state_fields and key != "versions"}
            state = {key: value for key, value in entry.items() if key in state_fields}
            history = entry.get("versions", [])
            validate_latest(state, history, self.paths(mod_id)[2])
            if schema_version == CURRENT_SCHEMA_VERSION:
                validate_v2_mod(metadata, history, self.paths(mod_id)[0])
            plan[mod_id] = metadata, history, state

        for mod_id, (metadata, history, state) in plan.items():
            mod_path, history_path, state_path = self.paths(mod_id)
            if mod_id in existing:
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

        for mod_id in existing.keys() - plan.keys():
            for path in self.paths(mod_id):
                path.unlink()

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

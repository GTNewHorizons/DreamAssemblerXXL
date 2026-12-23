import re
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from daxxl.models.artifact import github_repo
from daxxl.services.catalog_store import (
    CHANNELS,
    CURRENT_SCHEMA_VERSION,
    SCHEMA_VERSION,
    V1_MOD_FIELDS,
    V1_VERSION_FIELDS,
    CatalogStore,
    JsonObject,
    counter_path,
    json_text,
    read_counter,
    write_if_changed,
)


def legacy_id(value: str | None) -> int | None:
    return int(value) if value and re.fullmatch(r"[0-9]+", value) and int(value) > 0 else None


def convert_version(row: JsonObject, label: str, warnings: list[str]) -> JsonObject:
    url, page = (row.get(field) for field in ("download_url", "browser_download_url"))
    parsed = urlsplit(url or "")
    asset = re.fullmatch(r"/repos/([^/]+/[^/]+)/releases/assets/([0-9]+)", parsed.path) if parsed.netloc == "api.github.com" else None
    direct = re.fullmatch(r"/([^/]+/[^/]+)/releases/download/[^/]+/[^/]+", parsed.path) if parsed.netloc == "github.com" else None
    cf = row.get("curse_file")
    ref = {"project_id": legacy_id(cf.get("project_no")), "file_id": legacy_id(cf.get("file_no"))} if cf else {}
    if cf and (not ref["project_id"] or not ref["file_id"]):
        warnings.append(f"{label}: incomplete CurseForge reference {cf}")
    if row.get("modrinth_file"):
        raise ValueError(f"{label}: legacy Modrinth hashes do not identify an exact file")
    urls = {key: row[key] for key in ("download_url", "browser_download_url") if key in row}
    mirrors = {}
    if asset or direct:
        match = asset or direct
        assert match is not None
        origin = {"type": "github", "repo": match[1], "asset_id": int(asset[2]) if asset else None, **urls}
    elif parsed.hostname and parsed.hostname.endswith(".forgecdn.net"):
        origin = {"type": "curseforge", **ref, **urls}
        if not cf:
            warnings.append(f"{label}: CurseForge origin has no exact platform reference")
    else:
        origin = {"type": "external", **urls}
    if cf and origin["type"] != "curseforge":
        mirrors["curseforge"] = ref
    if not url:
        warnings.append(f"{label}: missing primary download URL")
    return {key: value for key, value in row.items() if key not in V1_VERSION_FIELDS} | {
        "origin": origin,
        "sha256": None,
        "required_mirrors": [],
        "platform_files": mirrors,
    }


def v1_to_v2(source: Path, destination: Path) -> JsonObject:
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Destination already exists: {destination}")
    store = CatalogStore(source)
    schema = store.schema()
    if schema["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"No forward catalog transformation from schema {schema['schema_version']} to V2")
    store.load()
    data = store.document()
    ids = {store.read_mod(mod_id)["name"]: mod_id for mod_id in store.ids()}
    warnings: list[str] = []
    for index, mod in enumerate(data["mods"]):
        name = mod["name"]
        source_type = mod.get("source", "github")
        repo = github_repo(mod.get("repo_url")) if source_type == "github" else None
        if source_type == "github" and not repo:
            warnings.append(f"{name}: no unambiguous tracked GitHub repository")
        if mod.get("disabled"):
            warnings.append(f"{name}: was disabled; check the rolling manifests")
        project_id = legacy_id(mod.get("project_id"))
        if mod.get("project_id") and (source_type != "curse" or project_id is None):
            raise ValueError(f"{name}: unmapped legacy project_id {mod['project_id']!r}")
        tags: dict[str, JsonObject] = {}
        history = []
        for row in mod["versions"]:
            tag = row["version_tag"]
            label = f"{name} {tag}"
            if tag in tags:
                if row != tags[tag]:
                    raise ValueError(f"{label}: distinct legacy files share this tag")
                warnings.append(f"{label}: consolidated an identical version row")
                continue
            tags[tag] = row
            history.append(convert_version(row, label, warnings))
        data["mods"][index] = {key: value for key, value in mod.items() if key not in V1_MOD_FIELDS} | {
            "versions": history,
            "legacy_section": "github_mods" if source_type == "github" else "external_mods",
            "auto_update": {"type": "github", "repo": repo} if repo else None,
            "expected_mirror_platforms": [],
            "curseforge_project_id": project_id,
            "modrinth_project_id": None,
        }

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".catalog-") as temp:
        stage = Path(temp) / "output"
        result = CatalogStore(stage)
        write_if_changed(result.schema_path, json_text(schema | {"schema_version": CURRENT_SCHEMA_VERSION}))
        result.write_document(data, ids)
        result.load()
        for channel in CHANNELS:
            read_counter(source, channel)
            output = counter_path(stage, channel)
            output.parent.mkdir(parents=True, exist_ok=True)
            copyfile(counter_path(source, channel), output)
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Destination already exists: {destination}")
        stage.rename(destination)
    return {"mods": len(ids), "versions": sum(len(mod["versions"]) for mod in data["mods"]), "warnings": warnings}

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import orjson

from daxxl.models.gtnh_release import parse_named_manifest
from daxxl.services.catalog_store import CURRENT_SCHEMA_VERSION, CatalogStore, JsonObject, json_text, parse_object, read_object, write_if_changed

MANIFESTS = Path("releases/manifests")


class ManifestCoverageError(ValueError):
    def __init__(self, missing: list[str], tags: list[str]) -> None:
        self.missing = missing
        self.tags = tags
        message = "Missing mods in retained manifests:\n- " + "\n- ".join(missing)
        if tags:
            message += "\nPre-existing missing tags (not blocking):\n- " + "\n- ".join(tags)
        super().__init__(message)


def stage_manifests(catalog: Path, source: Path, destination: Path, paths: tuple[Path, ...], *, cutover: bool = False) -> JsonObject:
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Destination already exists: {destination}")
    store = CatalogStore(catalog)
    if store.schema()["schema_version"] != CURRENT_SCHEMA_VERSION:
        raise ValueError("A V2 catalog is required to convert manifests")
    assets = store.load()
    commit = None

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(source), *args])

    def read_input(path: Path) -> JsonObject:
        if commit is None:
            return read_object(source / path)
        revision_path = f"{commit}:{path.as_posix()}"
        return parse_object(git("show", revision_path), revision_path)

    if cutover:
        if paths:
            raise ValueError("Cutover converts every tracked manifest; do not select individual files")
        commit = git("rev-parse", "--verify", "HEAD").decode().strip()
        tracked = git("ls-tree", "-r", "--name-only", "-z", commit, "--", MANIFESTS.as_posix())
        paths = tuple(Path(name) for name in tracked.decode().split("\0") if name.endswith(".json"))
    if not paths:
        raise ValueError("No manifests selected")

    output = {}
    missing, tags = [], []
    for path in sorted(set(paths)):
        if not path.is_relative_to(MANIFESTS) or path.suffix != ".json" or ".." in path.parts:
            raise ValueError(f"Not a manifest path: {path}")
        if not cutover and not (source / path).resolve().is_relative_to(source.resolve()):
            raise ValueError(f"Not a manifest path: {path}")
        release = parse_named_manifest(read_input(path), path)
        if not cutover and release.mods is not None:
            raise ValueError(f"{path}: already V2; no forward transformation")
        selected, errors = release.selections(assets)
        missing.extend(f"{path.as_posix()}: {error}" for error in errors)
        tags.extend(f"{path.as_posix()}: {mod.name} {info.version!r}" for mod, info in selected.values() if not mod.has_version(info.version))
        manifest, _ = release.as_v2(assets)
        output[path] = json_text(orjson.loads(manifest.json()))
    if missing:
        raise ManifestCoverageError(missing, tags)

    if cutover:
        index = read_input(Path("gtnh-modpack.json"))
        orphan = MANIFESTS / "2.9.0-RC-2-CF.json"
        if orphan not in output and orphan.stem in index["releases"]:
            index["releases"].remove(orphan.stem)
            output[Path("gtnh-modpack.json")] = json_text(index)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".manifests-") as temp:
        stage = Path(temp) / "output"
        for path, data in output.items():
            write_if_changed(stage / path, data)
            if path.is_relative_to(MANIFESTS):
                parse_named_manifest(read_object(stage / path), path)
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Destination already exists: {destination}")
        stage.rename(destination)
    report = {"manifests": [path.as_posix() for path in output if path.is_relative_to(MANIFESTS)], "missing_tags": tags}
    return report | {"source_commit": commit} if commit is not None else report

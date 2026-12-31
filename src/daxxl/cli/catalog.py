from collections import Counter
from collections.abc import Callable
from pathlib import Path
from shutil import rmtree
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISDIR, S_ISREG
from subprocess import CalledProcessError, check_output
from tempfile import TemporaryDirectory, mkdtemp

import click

from daxxl.cli.artifacts import cli as artifacts_cli
from daxxl.services.catalog_migration import v1_to_v2
from daxxl.services.catalog_store import (
    BUILD_METADATA_DIR,
    CHANNELS,
    ID_OVERRIDES,
    SCHEMA_VERSION,
    CatalogStore,
    JsonObject,
    asset_document,
    catalog_id,
    counter_path,
    json_text,
    read_counter,
    read_object,
    validated_assets,
    write_if_changed,
)
from daxxl.services.manifest_migration import stage_manifests


def v0_to_v1(source: Path, destination: Path) -> JsonObject:
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Destination already exists: {destination}")
    data = read_object(source)
    counters = {
        channel: {"latest": data.pop(f"latest_{channel.value}"), "latest_successful": data.pop(f"latest_successful_{channel.value}")} for channel in CHANNELS
    }
    validated_assets(data, source)

    mods = data["mods"]
    schema: JsonObject = {"schema_version": SCHEMA_VERSION}
    for index in range(len(mods) - 1, 0, -1):
        if mods[index - 1]["name"].lower() >= mods[index]["name"].lower():
            schema["leading_mods"] = [catalog_id(mod["name"]) for mod in mods[:index]]
            break
    anomalies = [
        f"{mod['name']}: {count} entries for {tag}"
        for mod in mods
        for tag, count in Counter(entry["version_tag"] for entry in mod.get("versions", [])).items()
        if count > 1
    ]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".catalog-") as temp:
        stage = Path(temp) / "output"
        store = CatalogStore(stage)
        write_if_changed(store.schema_path, json_text(schema))
        store.write_document(data)
        for channel, state in counters.items():
            write_if_changed(counter_path(stage, channel), json_text(state))
        if json_text(asset_document(store.load()), compact=True) != json_text(data, compact=True):
            raise ValueError(f"{source}: migrated catalog differs from its source")
        for channel, state in counters.items():
            if read_counter(stage, channel) != state:
                raise ValueError(f"{source}: migrated {channel.value} counters differ from their source")
        report = {
            "mods": len(mods),
            "versions": sum(len(mod.get("versions", [])) for mod in mods),
            "files": sorted(path.relative_to(stage).as_posix() for path in stage.rglob("*") if path.is_file()),
            "id_overrides": {mod["name"]: ID_OVERRIDES[mod["name"]] for mod in mods if mod["name"] in ID_OVERRIDES},
            "anomalies": anomalies,
        }
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Destination already exists: {destination}")
        stage.rename(destination)
    return report


def import_legacy_catalog(source: Path, destination: Path) -> JsonObject:
    return v0_to_v1(source / "gtnh-assets.json", destination)


MIGRATIONS: dict[int, Callable[[Path, Path], JsonObject]] = {
    0: import_legacy_catalog,
    1: v1_to_v2,
}


def checkout_schema(root: Path) -> int:
    legacy = root / "gtnh-assets.json"
    folders = (root / "catalog", root / BUILD_METADATA_DIR)
    if any(path.exists() or path.is_symlink() for path in folders):
        if legacy.exists() or legacy.is_symlink():
            raise ValueError("Both a V0 and a split catalog exist; use a checkout with only one catalog")
        if not all(path.is_dir() and not path.is_symlink() for path in folders):
            raise ValueError("Incomplete split catalog or counter directory")
        version = read_object(CatalogStore(root).schema_path).get("schema_version")
        if type(version) is not int or version < 1:
            raise ValueError(f"Unsupported catalog schema {version!r}")
        return version
    if not legacy.is_file() or legacy.is_symlink():
        raise ValueError(f"Missing tracked V0 catalog: {legacy.name}")
    return 0


def check_replaced_paths(source: Path, destination: Path) -> None:
    info = source.lstat()
    if not getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
        if S_ISDIR(info.st_mode) and destination.is_dir():
            for child in source.iterdir():
                check_replaced_paths(child, destination / child.name)
            return
        if S_ISREG(info.st_mode) and destination.is_file():
            return
    raise ValueError(f"Migration would discard a local entry: {source}")


def migrate_checkout(root: Path) -> JsonObject:
    def git(*args: str) -> bytes:
        return check_output(["git", "-C", str(root), *args])

    if Path(git("rev-parse", "--show-toplevel").decode().rstrip("\r\n")).resolve() != root.resolve():
        raise ValueError("Run migrate from the repository root")
    commit = git("rev-parse", "--verify", "HEAD").decode().strip()
    source_version = checkout_schema(root)
    latest = max(MIGRATIONS) + 1
    report: JsonObject = {
        "checkout": str(root.resolve()),
        "installed": True,
        "source_commit": commit,
        "source_schema": source_version,
        "schema_version": latest,
        "manifests_changed": False,
    }
    if source_version == latest:
        CatalogStore(root).load()
        for channel in CHANNELS:
            read_counter(root, channel)
        return report | {"changed": False}
    if source_version > latest:
        raise ValueError(f"Unsupported catalog schema {source_version}; latest supported schema is {latest}")
    steps = []
    for version in range(source_version, latest):
        if version not in MIGRATIONS:
            raise ValueError(f"No forward migration from schema {version} to {version + 1}")
        steps.append((version, MIGRATIONS[version]))

    legacy = root / "gtnh-assets.json"
    folders = ("catalog", BUILD_METADATA_DIR)
    inputs = [legacy.name] if source_version == 0 else list(folders)

    def check_checkout() -> None:
        if git("rev-parse", "--verify", "HEAD").decode().strip() != commit:
            raise ValueError("HEAD changed during migration")
        if git("status", "--porcelain", "--untracked-files=no", "--", *inputs):
            raise ValueError("Migration inputs have local changes; use a checkout with clean data files")
        if checkout_schema(root) != source_version:
            raise ValueError("Catalog schema changed during migration")

    check_checkout()
    if source_version == 0:
        git("ls-files", "--error-unmatch", "--", legacy.name)
    stage = Path(mkdtemp(dir=root, prefix=".migration-"))
    keep_stage = False
    try:
        catalog = root
        catalog_report: JsonObject = {}
        for version, transform in steps:
            destination = stage / str(version + 1)
            catalog_report = transform(catalog, destination)
            catalog = destination
        check_checkout()
        if source_version != 0:
            for name in folders:
                check_replaced_paths(root / name, catalog / name)
        original = stage / "original"
        original.mkdir()
        try:
            for name in folders:
                if source_version != 0:
                    (root / name).rename(original / name)
                (catalog / name).rename(root / name)
            if source_version == 0:
                legacy.unlink()
        except (OSError, KeyboardInterrupt):
            keep_stage = True
            try:
                for name in reversed(folders):
                    if not (catalog / name).exists():
                        (root / name).rename(catalog / name)
                    if (original / name).exists():
                        (original / name).rename(root / name)
                if source_version == 0 and not legacy.exists():
                    git("restore", f"--source={commit}", "--worktree", "--", legacy.name)
            except (OSError, KeyboardInterrupt, CalledProcessError) as error:
                raise ValueError(f"Migration rollback failed; recover the data staged at {stage}: {error}") from error
            keep_stage = False
            raise
    finally:
        if not keep_stage:
            rmtree(stage)
    return catalog_report | report | {"changed": True}


@click.group()
def cli() -> None:
    """Migrate or maintain catalog data."""


@cli.command("migrate")
def migrate_command() -> None:
    """Install the latest catalog in this checkout without rewriting manifests."""
    try:
        report = migrate_checkout(Path.cwd())
    except (OSError, ValueError, KeyError, CalledProcessError) as error:
        raise click.ClickException(str(error)) from error
    status = "installed" if report["changed"] else "already installed"
    click.echo(f"Catalog V{report['schema_version']} {status} in {report['checkout']}; manifests unchanged.", err=True)
    click.echo(json_text(report), nl=False)


cli.add_command(artifacts_cli)


def echo_staged(report: JsonObject, destination: Path) -> None:
    path = str(destination.resolve())
    click.echo(f"Staged at {path}; nothing installed in the checkout.", err=True)
    click.echo(json_text(report | {"staged_at": path, "installed": False}), nl=False)


@cli.command("v0-to-v1")
@click.argument("source", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
def import_command(source: Path, destination: Path) -> None:
    """Stage a V1 catalog without installing it."""
    try:
        report = v0_to_v1(source, destination)
    except (OSError, ValueError, KeyError) as error:
        raise click.ClickException(str(error)) from error
    echo_staged(report, destination)


@cli.command("v1-to-v2")
@click.argument("source", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
def upgrade_command(source: Path, destination: Path) -> None:
    """Stage a V2 catalog without installing it."""
    try:
        report = v1_to_v2(source, destination)
    except (OSError, ValueError, KeyError) as error:
        raise click.ClickException(str(error)) from error
    echo_staged(report, destination)


@cli.command("manifests-to-v2")
@click.argument("catalog", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("source", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.argument("destination", type=click.Path(path_type=Path))
@click.argument("paths", nargs=-1, type=click.Path(path_type=Path))
@click.option("--cutover", is_flag=True, help="Check and stage every tracked manifest in the source checkout.")
def manifests_command(catalog: Path, source: Path, destination: Path, paths: tuple[Path, ...], cutover: bool) -> None:
    """Stage V2 manifests without rewriting the source manifests."""
    try:
        report = stage_manifests(catalog, source, destination, paths, cutover=cutover)
    except (OSError, ValueError, KeyError, CalledProcessError) as error:
        raise click.ClickException(str(error)) from error
    echo_staged(report, destination)


if __name__ == "__main__":
    cli()

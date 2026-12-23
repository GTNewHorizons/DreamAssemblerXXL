import asyncio
from pathlib import Path
from typing import Literal

import click
from httpx import AsyncClient, HTTPError

from daxxl.models.artifact import GitHubTracking, Platform
from daxxl.services.artifact_service import ArtifactService, add_manual_version, declare_origin, reset_mirror, set_mirror
from daxxl.services.catalog_store import CURRENT_SCHEMA_VERSION, CatalogStore, read_object


@click.group("artifacts")
def cli() -> None:
    """Maintain explicit V2 source references."""


def open_catalog(root: Path, mod_id: str):
    store = CatalogStore(root)
    if store.schema()["schema_version"] != CURRENT_SCHEMA_VERSION:
        raise click.ClickException("A V2 catalog is required")
    assets = store.load()
    mod = assets.mods_by_id().get(mod_id)
    if mod is None:
        raise click.ClickException(f"Unknown catalog ID: {mod_id}")
    return store, assets, mod


@cli.command("add-version")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("tag")
@click.argument("filename")
@click.argument("reference", type=click.Path(path_type=Path, exists=True, dir_okay=False))
def add_version(root: Path, mod_id: str, tag: str, filename: str, reference: Path) -> None:
    """Declare a new tag with an explicit origin JSON object, without downloading it."""
    store, assets, mod = open_catalog(root, mod_id)
    try:
        add_manual_version(mod, tag, filename, declare_origin(read_object(reference)))
        store.save(assets)
    except (OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error


@cli.command("tracking")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("repo", required=False)
@click.option("--expect", type=click.Choice(["curseforge", "modrinth"]), multiple=True)
@click.option("--clear-expectations", is_flag=True)
def tracking(root: Path, mod_id: str, repo: str | None, expect: tuple[str, ...], clear_expectations: bool) -> None:
    """Set OWNER/REPO or omit it to disable tracking."""
    store, assets, mod = open_catalog(root, mod_id)
    try:
        if expect and clear_expectations:
            raise ValueError("Choose either --expect or --clear-expectations")
        mod.auto_update = GitHubTracking(repo=repo) if repo else None
        if expect or clear_expectations:
            mod.expected_mirror_platforms = list(dict.fromkeys(expect))
        store.save(assets)
    except (OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error


@cli.command("mirror")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("tag")
@click.argument("platform", type=click.Choice(["curseforge", "modrinth"]))
@click.argument("project")
@click.argument("file")
@click.option("--filename", help="Exact filename in a Modrinth version.")
def mirror(root: Path, mod_id: str, tag: str, platform: Platform, project: str, file: str, filename: str | None) -> None:
    """Set an exact mirror; a changed reference clears its previous approval."""
    store, assets, mod = open_catalog(root, mod_id)
    version = mod.get_version(tag)
    if version is None:
        raise click.ClickException(f"Unknown version: {tag}")
    try:
        set_mirror(version, platform, project, file, filename)
        store.save(assets)
    except (OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error


@cli.command("verify")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("tag")
@click.argument("platform", type=click.Choice(["origin", "curseforge", "modrinth"]))
@click.option("--approve", metavar="REASON", help="Verify a mirror's bytes and explicitly approve a difference.")
def verify(root: Path, mod_id: str, tag: str, platform: Literal["origin", "curseforge", "modrinth"], approve: str | None) -> None:
    """Fetch native metadata; only approval downloads a JAR."""
    store, assets, mod = open_catalog(root, mod_id)
    version = mod.get_version(tag)
    if version is None:
        raise click.ClickException(f"Unknown version: {tag}")

    async def enrich() -> None:
        async with AsyncClient() as client:
            await ArtifactService(client).verify_reference(
                version, None if platform == "origin" else platform, approve, lambda message: click.confirm(f"{mod.name}: {message}", abort=True)
            )

    try:
        asyncio.run(enrich())
        store.save(assets)
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        raise click.ClickException(str(error)) from error


@cli.command("reset-mirror")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("tag")
@click.argument("platform", type=click.Choice(["curseforge", "modrinth"]))
def reset_mirror_verification(root: Path, mod_id: str, tag: str, platform: Platform) -> None:
    """Clear a mirror's hashes and approval without changing its identifiers."""
    store, assets, mod = open_catalog(root, mod_id)
    version = mod.get_version(tag)
    if version is None:
        raise click.ClickException(f"Unknown version: {tag}")
    try:
        reset_mirror(version, platform)
        click.confirm(f"Clear {platform} hashes and approval for {mod.name} {tag}? The file must be verified again.", abort=True)
        store.save(assets)
    except (OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error


@cli.command("accept-republication")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("tag")
def accept_republication(root: Path, mod_id: str, tag: str) -> None:
    """Verify a provider's replacement and explicitly accept it under the same tag."""
    store, assets, mod = open_catalog(root, mod_id)
    old = mod.get_version(tag)
    if old is None:
        raise click.ClickException(f"Unknown version: {tag}")

    async def candidate_from_origin():
        async with AsyncClient() as client:
            return await ArtifactService(client).republication(mod, old)

    try:
        candidate, details = asyncio.run(candidate_from_origin())
        click.echo(details)
        click.confirm("Replace the JAR for every release selecting this tag? No manifest will be rewritten.", abort=True)
        old.origin = candidate.origin
        old.sha256 = candidate.sha256
        old.filename = candidate.filename
        store.save(assets)
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        raise click.ClickException(str(error)) from error

import asyncio
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote, unquote, urlsplit

import click
from httpx import AsyncClient, HTTPError
from pydantic import parse_obj_as

from daxxl.models.artifact import (
    ApprovedDifference,
    CurseForgeFile,
    CurseForgeOrigin,
    ExternalOrigin,
    GitHubOrigin,
    GitHubTracking,
    ModrinthFileReference,
    ModrinthOrigin,
    Origin,
)
from daxxl.models.gtnh_version import GTNHVersion, version_from_release
from daxxl.services.artifact_service import ArtifactService, github_headers, platform_reference
from daxxl.services.catalog_store import CURRENT_SCHEMA_VERSION, CatalogStore, read_object
from daxxl.utils import AttributeDict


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


def read_origin(path: Path) -> Origin:
    data = read_object(path)
    if "digests" in data:
        raise ValueError("Do not enter hashes; use artifacts verify or let DAXXL compute them")
    origin = parse_obj_as(cast(type[Origin], Origin), data)
    if isinstance(origin, GitHubOrigin) and not origin.asset_id:
        raise ValueError("GitHub origin requires an exact asset ID")
    if isinstance(origin, CurseForgeOrigin) and (not origin.project_id or not origin.file_id):
        raise ValueError("CurseForge origin requires project and file IDs")
    if isinstance(origin, ModrinthOrigin) and not (origin.project_id and origin.version_id and origin.filename):
        raise ValueError("Modrinth origin requires project, version and filename")
    if isinstance(origin, ExternalOrigin) and urlsplit(origin.download_url or "").scheme not in {"http", "https"}:
        raise ValueError("External origin requires a direct HTTP(S) download URL")
    return origin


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
        if any(version.version_tag == tag for version in mod.versions):
            raise ValueError(f"Tag already exists: {tag}")
        if not tag.strip() or not filename.lower().endswith(".jar") or "/" in filename or "\\" in filename:
            raise ValueError("Provide a tag and a JAR filename, not a path")
        mod.add_version(GTNHVersion(version_tag=tag, filename=filename, origin=read_origin(reference)))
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
def mirror(root: Path, mod_id: str, tag: str, platform: str, project: str, file: str, filename: str | None) -> None:
    """Set an exact mirror; this clears any previous approval."""
    store, assets, mod = open_catalog(root, mod_id)
    version = mod.get_version(tag)
    if version is None or version.origin is None:
        raise click.ClickException(f"Unknown version: {tag}")
    if version.origin.type == platform:
        raise click.ClickException("A native origin cannot also be a mirror")
    try:
        if platform == "curseforge":
            version.platform_files.curseforge = CurseForgeFile(project_id=int(project), file_id=int(file))
        else:
            if not filename:
                raise ValueError("A Modrinth file requires --filename")
            version.platform_files.modrinth = ModrinthFileReference(project_id=project, version_id=file, filename=filename)
        version.__fields_set__.add("platform_files")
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
    if version is None or version.origin is None:
        raise click.ClickException(f"Unknown version: {tag}")
    origin = version.origin
    native = None if platform == "origin" else platform_reference(version, platform)
    reference = origin if platform == "origin" else native
    if reference is None:
        raise click.ClickException("Reference missing or unverified in the catalog")

    async def enrich() -> None:
        async with AsyncClient() as client:
            service = ArtifactService(client)
            metadata = await service.metadata(reference)
            _, digests = metadata
            for algorithm, digest in digests.items():
                stored = reference.digests.get(algorithm)
                reference_hash = version.sha256 if reference is origin and algorithm == "sha256" else None
                if stored not in {None, digest} or reference_hash not in {None, digest}:
                    raise ValueError(f"{algorithm} changed; review the origin or update the mirror reference explicitly")
            if approve is not None:
                if native is None or native is origin:
                    raise ValueError("Only a distinct platform file can be approved")
                if version.sha256 is None:
                    raise ValueError("Verify the reference JAR through a build first")
                observed = await service.observed_platform_hash(native, metadata=metadata)
                if observed == version.sha256:
                    raise ValueError("The reference already matches; no difference to approve")
                approval = ApprovedDifference(sha256=observed, reason=approve)
                click.confirm(f"Approve {platform} SHA-256 {observed} instead of {version.sha256} for {mod.name} {tag}?", abort=True)
                if isinstance(native, (CurseForgeFile, ModrinthFileReference)):
                    native.approved_difference = approval
            reference.digests = reference.digests | digests
            if reference is origin and "sha256" in digests:
                version.sha256 = digests["sha256"]

    try:
        asyncio.run(enrich())
        store.save(assets)
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        raise click.ClickException(str(error)) from error


@cli.command("accept-republication")
@click.argument("root", type=click.Path(path_type=Path, exists=True, file_okay=False))
@click.argument("mod_id")
@click.argument("tag")
def accept_republication(root: Path, mod_id: str, tag: str) -> None:
    """Verify a provider's replacement and explicitly accept it under the same tag."""
    store, assets, mod = open_catalog(root, mod_id)
    old = mod.get_version(tag)
    if old is None or not isinstance(old.origin, (GitHubOrigin, CurseForgeOrigin, ModrinthOrigin)):
        raise click.ClickException("Expected a recorded GitHub, CurseForge or Modrinth origin")
    origin = old.origin
    old_hash = old.sha256 or origin.digests.get("sha256")

    async def candidate_from_origin():
        if isinstance(origin, (CurseForgeOrigin, ModrinthOrigin)):
            if old_hash is None:
                raise ValueError("There is no verified SHA-256 to establish a change under this exact platform reference")
            replacement = origin.copy(deep=True)
            async with AsyncClient() as client:
                artifacts = ArtifactService(client)
                download, digests = await artifacts.metadata(replacement)
                if not digests:
                    raise ValueError("The provider supplies no digest for the replacement")
                sha256 = await artifacts.observed_platform_hash(replacement, metadata=(download, digests))
            replacement.download_url = download
            replacement.digests = digests
            filename = replacement.filename if isinstance(replacement, ModrinthOrigin) else unquote(urlsplit(download or "").path.rsplit("/", 1)[-1])
            return GTNHVersion(version_tag=tag, origin=replacement, filename=filename, sha256=sha256)
        url = f"https://api.github.com/repos/{origin.repo}/releases/tags/{quote(tag, safe='')}"
        async with AsyncClient() as client:
            response = await client.get(url, headers=github_headers(url, json=True))
            response.raise_for_status()
            release = AttributeDict(response.json())
            if release.tag_name != tag:
                raise ValueError("GitHub returned a different tag")
            candidate = version_from_release(release, mod.versionable_type, repo=origin.repo)
            if candidate is None or not isinstance(candidate.origin, GitHubOrigin) or candidate.origin.asset_id is None or not candidate.sha256:
                raise ValueError("The replacement was not uniquely identified and verified")
            if candidate.origin.asset_id != origin.asset_id or old_hash not in (None, candidate.sha256):
                asset_url = f"https://api.github.com/repos/{origin.repo}/releases/assets/{candidate.origin.asset_id}"
                await ArtifactService(client).observed_platform_hash(candidate.origin, metadata=(asset_url, {"sha256": candidate.sha256}))
            return candidate

    try:
        candidate = asyncio.run(candidate_from_origin())
        if candidate is None or candidate.origin is None or not candidate.sha256 or not candidate.filename:
            raise ValueError("The replacement was not uniquely identified and verified")
        old_ref = origin.dict(exclude={"digests", "browser_download_url", "download_url"})
        new_ref = candidate.origin.dict(exclude={"digests", "browser_download_url", "download_url"})
        if old_ref == new_ref and old_hash is None:
            raise ValueError("The reference is unchanged; use artifacts verify to record its first digest")
        if (old_ref, old_hash) == (new_ref, candidate.sha256):
            raise ValueError("The exact origin reference has not changed")
        click.echo(f"Old: {old_ref} {old_hash}\nNew: {new_ref} {candidate.sha256}")
        click.confirm("Replace the JAR for every release selecting this tag? No manifest will be rewritten.", abort=True)
        old.origin = candidate.origin
        old.sha256 = candidate.sha256
        old.filename = candidate.filename
        store.save(assets)
    except (HTTPError, OSError, ValueError, KeyError, TypeError) as error:
        raise click.ClickException(str(error)) from error

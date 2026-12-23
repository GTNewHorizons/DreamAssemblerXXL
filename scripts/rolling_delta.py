import argparse
import fnmatch
import re
import subprocess
from pathlib import Path


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def output_paths(channel: str) -> tuple[str, ...]:
    return (
        "catalog/config.json",
        "catalog/translations.json",
        "catalog/state/",
        "catalog/versions/",
        f"automated-builds-metadata/{channel}.json",
        f"releases/manifests/{channel}.json",
        f"releases/manifests/previous_{channel}.json",
        f"releases/readmes/README_{channel}.MD",
        f"releases/changelogs/{channel} builds/",
        f"releases/changelogs/changelog from * to {channel}.md",
    )


def capture(channel: str, bundle: Path) -> None:
    paths = output_paths(channel)
    present = [path for path in paths if git("ls-files", "--cached", "--others", "--exclude-standard", "--", path)]
    if present:
        git("add", "-A", "--", *present)
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "base.txt").write_bytes(git("rev-parse", "HEAD"))
    (bundle / "delta.patch").write_bytes(git("diff", "--cached", "--binary", "--no-renames", "--", *paths))


def validate_patch(channel: str, patch: Path) -> None:
    scopes = output_paths(channel)
    for record in git("apply", "--numstat", "-z", str(patch)).split(b"\0")[:-1]:
        fields = record.split(b"\t", 2)
        if len(fields) != 3 or not fields[2]:
            raise ValueError("Build delta contains an invalid path or rename")
        path = fields[2].decode()
        if not any(path.startswith(scope) if scope.endswith("/") else fnmatch.fnmatchcase(path, scope) for scope in scopes):
            raise ValueError(f"Build delta contains a path outside {channel}: {path}")


def apply(channel: str, bundle: Path) -> None:
    base = (bundle / "base.txt").read_text().strip()
    if not re.fullmatch(r"[a-f0-9]{40}", base):
        raise ValueError("Invalid build checkout SHA")
    git("merge-base", "--is-ancestor", base, "HEAD")
    other_channel = "experimental" if channel == "daily" else "daily"
    git(
        "diff",
        "--quiet",
        base,
        "HEAD",
        "--",
        "catalog",
        "gtnh-modpack.json",
        "repo-blacklist.json",
        "releases/manifests",
        "src",
        "scripts",
        "client_assets",
        "server_assets",
        "uv.lock",
        "pyproject.toml",
        "readme_template.md",
        "icon.png",
        "overrides.png",
        "overrideslash.png",
        "licenses_from_boubou.json",
        ".gitattributes",
        ".gitignore",
        ".github/workflows",
        *output_paths(channel),
        f":(exclude)releases/manifests/{other_channel}.json",
        f":(exclude)releases/manifests/previous_{other_channel}.json",
    )
    git("diff", "--quiet", "HEAD", "--")
    patch = bundle / "delta.patch"
    if not patch.stat().st_size:
        return
    validate_patch(channel, patch)
    git("apply", "--check", "--index", str(patch))
    git("apply", "--index", str(patch))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("capture", "apply"))
    parser.add_argument("channel", choices=("daily", "experimental"))
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    if args.operation == "capture":
        capture(args.channel, args.bundle)
    else:
        try:
            apply(args.channel, args.bundle)
        except (subprocess.CalledProcessError, ValueError) as error:
            parser.exit(1, f"Build delta rejected; rebuild from master: {error}\n")


if __name__ == "__main__":
    main()

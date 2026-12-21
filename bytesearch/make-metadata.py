"""Writes a ByteSearch metadata file for a GTNH pack manifest (see bytesearch/README.md)."""

import argparse
import json
import re
from pathlib import Path
from typing import Any

PACK_SIDES = {
    "CLIENT": {"BOTH", "CLIENT"},
    "CLIENT_JAVA9": {"BOTH", "CLIENT", "BOTH_JAVA9", "CLIENT_JAVA9"},
    "SERVER": {"BOTH", "SERVER"},
    "SERVER_JAVA9": {"BOTH", "SERVER", "BOTH_JAVA9", "SERVER_JAVA9"},
}

# The assembler stores jars under the asset filename with these characters replaced (daxxl.assembler.downloader.sanitize).
FORBIDDEN_FILENAME_CHARS = re.compile(r'[<>:"\/|\?\*]')


def build_metadata(manifest: dict[str, Any], assets: dict[str, Any], run_number: str | None, pack_side: str | None) -> dict[str, Any]:
    mods_by_name = {mod["name"]: mod for mod in assets["mods"]}
    included_sides = PACK_SIDES[pack_side] if pack_side else None
    artifacts: list[dict[str, Any]] = []
    missing: list[dict[str, str]] = []

    for section in ("github_mods", "external_mods"):
        for name, entry in sorted(manifest[section].items()):
            version_tag = entry["version"]
            side = entry.get("side", "BOTH")
            if included_sides is not None and side not in included_sides:
                continue
            mod = mods_by_name.get(name)
            if mod is None:
                missing.append({"name": name, "version": version_tag, "reason": "not in gtnh-assets.json"})
                continue
            version = next((v for v in mod.get("versions", []) if v.get("version_tag") == version_tag), None)
            if version is None:
                missing.append({"name": name, "version": version_tag, "reason": "version not in gtnh-assets.json"})
                continue
            filename = version.get("filename")
            if not filename:
                missing.append({"name": name, "version": version_tag, "reason": "version has no file"})
                continue

            artifact: dict[str, Any] = {
                "file": FORBIDDEN_FILENAME_CHARS.sub("_", filename),
                "name": name,
                "version": version_tag,
                "attributes": {"side": side, "source": mod.get("source") or "github"},
            }
            repo_url = mod.get("repo_url")
            # External mod versions are CurseForge/other versions, not git tags of repo_url.
            if section == "github_mods" and repo_url and not mod.get("private", False):
                artifact["sourceUrlTemplate"] = f"{repo_url.rstrip('/')}/blob/{version_tag}/src/main/java/{{path}}#L{{line}}"
            artifacts.append(artifact)

    label = f"GTNH {manifest['version']}"
    if run_number:
        label += f" #{run_number}"
    return {"label": label, "version": manifest["config"], "artifacts": artifacts, "missing": missing}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="pack manifest, e.g. releases/manifests/daily.json")
    parser.add_argument("--assets", type=Path, required=True, help="gtnh-assets.json")
    parser.add_argument("--out", type=Path, required=True, help="metadata file to write")
    parser.add_argument("--run-number", help="workflow run number, added to the label")
    parser.add_argument("--side", choices=sorted(PACK_SIDES), help="only list the mods the pack variant of this side contains")
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    assets = json.loads(args.assets.read_text(encoding="utf-8"))
    metadata = build_metadata(manifest, assets, args.run_number, args.side)
    args.out.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(f"{args.out}: {len(metadata['artifacts'])} artifacts, {len(metadata['missing'])} missing")
    for entry in metadata["missing"]:
        print(f"  missing {entry['name']} {entry['version']}: {entry['reason']}")


if __name__ == "__main__":
    main()

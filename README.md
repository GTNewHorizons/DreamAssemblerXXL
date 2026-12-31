# DreamAssemblerXXL

A replacement for DreamMasterXXL, minus the nerfs.

* [catalog](catalog): Committed V2 catalog, with per-mod metadata, JSONL version histories, and discovered state
* [automated-builds-metadata](automated-builds-metadata): Committed daily and experimental build counters
* [releases](releases): Manifests for each officially released modpack version
* [repo-blacklist.json](repo-blacklist.json): GitHub repositories that are not part of the pack

The V0 `gtnh-assets.json` has been migrated and removed from this branch. Older versions
remain in Git history. See [migration and production cutover](usage.md#catalog-migration-and-rolling-builds).

### CLI - CLI Tools
* `uv run --locked python -m daxxl.cli.catalog migrate`: Validate and install the latest catalog in this checkout, without rewriting manifests.
* `uv run python -m daxxl.cli.catalog v0-to-v1 gtnh-assets.json STAGE`: Split a legacy catalog offline into a new staging directory.
* `uv run python -m daxxl.cli.catalog v1-to-v2 V1_STAGE V2_STAGE`: Upgrade the split catalog offline. See [staging and verification](usage.md#catalog-migration-and-rolling-builds).
* [assemble_daily.py](src/daxxl/cli/assemble_daily.py): Assemble a new daily build (needs the manifest to exist prior to run this)
* [assemble_experimental.py](src/daxxl/cli/assemble_experimental.py): Assemble a new experimental build (needs the manifest to exist prior to run this)
* [assemble_release.py](src/daxxl/cli/assemble_release.py): Assemble a release ZIP (CLIENT/SERVER)
* [download_mod.py](src/daxxl/cli/download_mod.py): Download the given mod to the cache
* [download_release.py](src/daxxl/cli/download_release.py): Download an entire release to the cache
* [generate_daily.py](src/daxxl/cli/generate_daily.py): Generate a manifest for a daily release based on the latest non-pre version for all mods and config
* [generate_experimental.py](src/daxxl/cli/generate_experimental.py): Generate a manifest for a experimental release based on the latest version for all mods and config
* [update_check.py](src/daxxl/cli/update_check.py): Check for new releases on GitHub

### Assembler - Modpack Assemble!
* [downloader.py](src/daxxl/assembler/downloader.py): Download and cache the pack's mods
* [zip_assembler.py](src/daxxl/assembler/platforms/zip_assembler.py) Assemble the client and server pack (ZIP)
* [prism.py](src/daxxl/assembler/platforms/prism.py) Assemble the pack for Prism Launcher
* [technic.py](src/daxxl/assembler/platforms/technic.py) Assemble the pack for Technic
* [curse.py](src/daxxl/assembler/platforms/curse.py) Assemble the pack for CurseForge using verified native files or overrides
* [modrinth.py](src/daxxl/assembler/platforms/modrinth.py) Native Modrinth export is not implemented; the existing mobile `.mrpack` uses [mobile.py](src/daxxl/assembler/platforms/mobile.py)

### GUI
* [gui2.py](src/daxxl/gui/gui2.py): Default Tkinter workspace. Run `gui.bat` on Windows or `uv run --locked python -m daxxl.gui.gui2`.
* [gui.py](src/daxxl/gui/gui.py): Legacy interface, available with `uv run --locked python -m daxxl.gui.gui`.
* Technic/Solder publication is an operator-run GUI task: [setup and usage](usage.md#publish-a-new-version-to-technic-solder).

# Note to contributors
Code PRs should always be done against the master branch.

# Github Personal Access Token

A personal access token is required to hit the github API without getting rate limited, and to be able to view any private repositories.  
Create a github personal access token with the following permissions, and paste it into `~/.github_personal_token` on linux or `C:\users\<you>\.github_personal_token` 
on Windows, with a newline at the end.

![image](https://user-images.githubusercontent.com/1894689/162634764-7d343964-bdee-4e87-aa4a-8aa2fd90cd2c.png)

![image](https://user-images.githubusercontent.com/1894689/162634755-f625cdf8-6f1b-4f80-adef-b37f97a8301f.png)

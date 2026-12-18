# ByteSearch index

The daily build (`.github/workflows/daily-modpack-build.yml`) builds a [ByteSearch](https://github.com/Alexdoru/ByteSearch) index of the
Java 17-26 client pack and uploads it as the `bytesearch-index` artifact of the run (`gtnh-daily.bsindex` + the info JSON
`gtnh-daily-index.json`). Mod repositories download it from the latest successful daily run to check their PRs for linkage errors
against the rest of the pack.

All steps continue on error, so a ByteSearch problem never fails the daily build.

## Files

| File | Purpose |
| --- | --- |
| `make-metadata.py` | Writes the ByteSearch metadata file (mod names, versions, source links) from `releases/manifests/daily.json` and `gtnh-assets.json`. No dependencies. |
| `bytesearch-gtnh.json` | ByteSearch config: Forge's reflection helpers (`ReflectionHelper`, `ObfuscationReflectionHelper`). Also used by the PR checks. |
| `platform/` | Gradle project that builds the platform classes (Minecraft + Forge, see below). |

The ByteSearch release used is set by `BYTESEARCH_VERSION` at the top of the workflow.

## Steps

After "Relocate built zips", the `build` job:

1. Extracts `*/.minecraft/mods/*` from `GTNH-daily-<today>-mmcprism-java17-26.zip` into `$RUNNER_TEMP/bytesearch`.
2. Sets up Java 25.
3. Restores the platform jars from the Actions cache, or builds them with `gradle -p bytesearch/platform platformJars` and saves them.
   The cache key is the hash of `bytesearch/platform/**`, so the jars are only rebuilt when that project changes.
4. Downloads the ByteSearch release jar, runs `make-metadata.py --side CLIENT_JAVA9` (only the mods of that pack variant) and
   `bytesearch index` with the mods folder as classpath, the platform jars, the metadata and `bytesearch-gtnh.json`.
5. Uploads `bytesearch-index` (default artifact retention), then deletes its temporary folders.

## Platform classes

Release jars reference Minecraft with MCP class names and SRG member names (`func_12345_a`), and they call methods that Forge adds
to Minecraft classes (`Block.isLadder`, …). The platform therefore has to be Minecraft 1.7.10 **with Forge's patches applied, in SRG
names**. No published jar has that:

- the Forge universal jar contains its changes to Minecraft classes only as binary patches against Mojang's obfuscated (notch)
  classes, applied at load time, and its own classes also reference Minecraft by notch names;
- RetroFuturaGradle's `srg_merged_minecraft.jar` is SRG-named but unpatched, and `recompiled_minecraft-1.7.10.jar` is patched but
  MCP-named and recompiled from decompiled source.

`platform/build.gradle.kts` rebuilds what Forge does at runtime, using RetroFuturaGradle (RFG) for the downloads and remapping:

1. `binpatchClient` / `binpatchServer`: apply the universal jar's `binpatch/client` and `binpatch/server` patches to Mojang's
   `client.jar` / `server.jar` (checksums are verified), and add every class of the universal jar.
2. `mergePatchedSidedJars`: merge both sides with RFG's `MergeSidedJarsTask` (MCP's merge config).
3. `srgifyBinpatchedJar` (RFG's task, reconfigured to stop at SRG names instead of going on to MCP names): remap notch to SRG and
   apply Forge's own access transformers (`fml_at.cfg`, `forge_at.cfg`), as Forge does at runtime.
4. `platformJars`: copies the result (`minecraft-1.7.10-forge-10.13.4.1614-srg.jar`) and Minecraft's and Forge's libraries
   (guava, netty, lwjgl 2, launchwrapper, …) into `build/platform/`.

RFG's own `installBinaryPatchedVersion` isn't used: in RFG 2.0.4 it fails (the unpacked patch jar is read back before it's finished),
discards the patched bytes, and uses userdev's devbinpatches, whose checksums don't match RFG's merged jar.

Minecraft classes are only cached, never published.

To build the platform locally (Java 25 needed, RFG 2.0.4 runs on Java 25 only): `gradle -p bytesearch/platform platformJars`
with Gradle 9.4.

## Limitations

- Access transformers of mods aren't applied to the platform, so a mod that relies on its own access transformer to reach a
  private Minecraft member shows up as `ILLEGAL_ACCESS` in a whole-pack check (`--all`). PR checks compare the PR jar against the
  base version, so such findings are only reported when the PR adds new ones.
- The platform has lwjgl 2 (what mods are compiled against), although the Java 17-26 pack runs lwjgl3ify.

## Measurements

Locally, with the GTNH 2.9.2 mods folder (238 jars): building the platform takes about 5 s once RFG's downloads are cached, and
`index` about 4 s (294 artifacts, 146k classes, 60 MB). Run time on GitHub Actions: not measured yet.

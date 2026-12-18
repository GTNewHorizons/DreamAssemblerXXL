import com.gtnewhorizons.retrofuturagradle.fg12shadow.com.nothome.delta.GDiffPatcher
import com.gtnewhorizons.retrofuturagradle.mcp.MergeSidedJarsTask
import com.gtnewhorizons.retrofuturagradle.mcp.DeobfuscateTask
import com.gtnewhorizons.retrofuturagradle.shadow.lzma.sdk.lzma.Decoder
import com.gtnewhorizons.retrofuturagradle.shadow.lzma.streams.LzmaInputStream
import com.gtnewhorizons.retrofuturagradle.shadow.org.apache.commons.compress.java.util.jar.Pack200
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.DataInputStream
import java.util.jar.JarInputStream
import java.util.jar.JarOutputStream
import java.util.zip.Adler32
import java.util.zip.ZipEntry
import java.util.zip.ZipFile
import java.util.zip.ZipOutputStream

plugins {
    id("com.gtnewhorizons.retrofuturagradle") version "2.0.4"
}

minecraft {
    mcVersion.set("1.7.10")
}

repositories {
    mavenCentral()
}

/**
 * Applies the binary patches of the Forge universal jar to one side's vanilla jar (notch names), as Forge does at runtime,
 * and adds every class of the universal jar: Forge/FML reference Minecraft by notch names too and are remapped at runtime,
 * so they go through the same notch-to-SRG step.
 *
 * Not RFG's installBinaryPatchedVersion (2.0.4): it never finishes the unpacked patch jar before reading it back (EOFException),
 * discards the result of GDiffPatcher.patch, and uses userdev's devbinpatches, whose checksums don't match RFG's merged jar.
 */
abstract class ApplyBinPatches : DefaultTask() {
    @get:InputFile
    abstract val vanillaJar: RegularFileProperty

    @get:InputFile
    abstract val forgeUniversalJar: RegularFileProperty

    @get:Input
    abstract val side: Property<String>

    @get:OutputFile
    abstract val outputJar: RegularFileProperty

    private class ClassPatch(val existsAtTarget: Boolean, val inputChecksum: Int, val patch: ByteArray)

    @TaskAction
    fun apply() {
        val patches = ZipFile(forgeUniversalJar.get().asFile).use { zip ->
            loadPatches(zip.getInputStream(zip.getEntry("binpatches.pack.lzma")).readBytes())
        }
        val patcher = GDiffPatcher()
        val written = HashSet<String>()
        ZipOutputStream(outputJar.get().asFile.outputStream().buffered()).use { out ->
            fun write(name: String, data: ByteArray) {
                if (written.add(name)) {
                    out.putNextEntry(ZipEntry(name))
                    out.write(data)
                    out.closeEntry()
                }
            }
            ZipFile(vanillaJar.get().asFile).use { zip ->
                for (entry in zip.entries()) {
                    if (entry.isDirectory || entry.name.startsWith("META-INF/")) continue
                    var data = zip.getInputStream(entry).readBytes()
                    val patch = patches.remove(entry.name)
                    if (patch != null) {
                        val checksum = Adler32().apply { update(data) }.value.toInt()
                        check(checksum == patch.inputChecksum) { "Checksum mismatch for ${entry.name}" }
                        data = patcher.patch(data, patch.patch)
                    }
                    write(entry.name, data)
                }
            }
            for ((name, patch) in patches) {
                check(!patch.existsAtTarget) { "No class in the vanilla jar for patch $name" }
                write(name, patcher.patch(ByteArray(0), patch.patch))
            }
            ZipFile(forgeUniversalJar.get().asFile).use { zip ->
                for (entry in zip.entries()) {
                    if (!entry.isDirectory && entry.name.endsWith(".class")) {
                        write(entry.name, zip.getInputStream(entry).readBytes())
                    }
                }
            }
        }
    }

    private fun loadPatches(packedLzma: ByteArray): MutableMap<String, ClassPatch> {
        val packed = LzmaInputStream(ByteArrayInputStream(packedLzma), Decoder()).use { it.readBytes() }
        val unpacked = ByteArrayOutputStream()
        JarOutputStream(unpacked).use { Pack200.newUnpacker().unpack(ByteArrayInputStream(packed), it) }
        val patchName = Regex("binpatch/${side.get()}/.*\\.binpatch")
        val patches = HashMap<String, ClassPatch>()
        JarInputStream(ByteArrayInputStream(unpacked.toByteArray())).use { jar ->
            while (true) {
                val entry = jar.nextJarEntry ?: break
                if (!entry.name.matches(patchName)) continue
                DataInputStream(ByteArrayInputStream(jar.readBytes())).use { input ->
                    input.readUTF()
                    val sourceClassName = input.readUTF()
                    input.readUTF()
                    val existsAtTarget = input.readBoolean()
                    val inputChecksum = if (existsAtTarget) input.readInt() else 0
                    val patch = ByteArray(input.readInt()).also { input.readFully(it) }
                    patches[sourceClassName.replace('.', '/') + ".class"] = ClassPatch(existsAtTarget, inputChecksum, patch)
                }
            }
        }
        return patches
    }
}

val vanillaMerge = tasks.named<MergeSidedJarsTask>("mergeVanillaSidedJars")
val universalJar = provider { configurations["forgeUniversal"].files.single { it.name.endsWith("-universal.jar") } }

fun registerBinPatch(sideName: String, vanillaJarOf: (MergeSidedJarsTask) -> RegularFileProperty) =
    tasks.register<ApplyBinPatches>("binpatch${sideName.replaceFirstChar { it.uppercase() }}") {
        dependsOn("downloadVanillaJars")
        vanillaJar.set(vanillaMerge.flatMap { vanillaJarOf(it) })
        forgeUniversalJar.fileProvider(universalJar)
        side.set(sideName)
        outputJar.set(layout.buildDirectory.file("rfg/binpatched_$sideName.jar"))
    }

val binpatchClient = registerBinPatch("client") { it.clientJar }
val binpatchServer = registerBinPatch("server") { it.serverJar }

val mergePatchedSidedJars = tasks.register<MergeSidedJarsTask>("mergePatchedSidedJars") {
    clientJar.set(binpatchClient.flatMap { it.outputJar })
    serverJar.set(binpatchServer.flatMap { it.outputJar })
    mergeConfigFile.set(vanillaMerge.flatMap { it.mergeConfigFile })
    mergeConfig.set(vanillaMerge.flatMap { it.mergeConfig })
    mcVersion.set(vanillaMerge.flatMap { it.mcVersion })
    outputJar.set(layout.buildDirectory.file("rfg/binpatched_merged.jar"))
}

// Release jars reference Minecraft members by SRG names, so stop at SRG instead of going on to MCP names.
val srgify = tasks.named<DeobfuscateTask>("srgifyBinpatchedJar") {
    setDependsOn(listOf(mergePatchedSidedJars, "generateForgeSrgMappings"))
    inputJar.set(mergePatchedSidedJars.flatMap { it.outputJar })
    fieldCsv.set(null as RegularFile?)
    methodCsv.set(null as RegularFile?)
}

tasks.register<Sync>("platformJars") {
    from(srgify.flatMap { it.outputJar }) { rename { "minecraft-1.7.10-forge-10.13.4.1614-srg.jar" } }
    from(configurations.named("patchedMinecraft")) { exclude("*natives*", "forge-*") }
    from(configurations.named("lwjgl2Classpath")) { exclude("*natives*") }
    into(layout.buildDirectory.dir("platform"))
}

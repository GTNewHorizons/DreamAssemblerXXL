import com.gtnewhorizons.retrofuturagradle.mcp.DeobfuscateTask

plugins {
    id("com.gtnewhorizons.retrofuturagradle") version "2.0.10"
}

minecraft {
    mcVersion.set("1.7.10")
}

repositories {
    mavenCentral()
}

// srgifyBinpatchedJar: vanilla client and server jars with the Forge universal jar's per-side binpatches applied,
// merged, and remapped from notch to SRG names, Forge/FML classes included.
val srgify = tasks.named<DeobfuscateTask>("srgifyBinpatchedJar")

tasks.register<Sync>("platformJars") {
    from(srgify.flatMap { it.outputJar }) { rename { "minecraft-1.7.10-forge-10.13.4.1614-srg.jar" } }
    from(configurations.named("patchedMinecraft")) { exclude("*natives*", "forge-*") }
    from(configurations.named("lwjgl2Classpath")) { exclude("*natives*") }
    into(layout.buildDirectory.dir("platform"))
}

def escape: gsub("\\|"; "\\|") | gsub("[\r\n]"; " ");
if .schema_version == 2 then .mods
elif has("schema_version") then error("Unsupported manifest schema")
else .github_mods + .external_mods end
| "| Mod | Version | Side |", "| --- | ------- | ---- |",
  (to_entries | sort_by(.key | ascii_downcase)[] | .key as $mod
   | (if (.value | type) == "string" then {version: .value} else .value end)
   | "| \($mod | escape) | \((.version_tag // .version) | escape) | \(.side // "default") |")

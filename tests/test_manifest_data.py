from collections import Counter
from pathlib import Path

from daxxl.cli.catalog import v0_to_v1
from daxxl.defs import ROOT_DIR
from daxxl.services.catalog_migration import v1_to_v2
from daxxl.services.catalog_store import CatalogStore


def test_asset_names_are_unique(tmp_path: Path) -> None:
    root = ROOT_DIR
    source = root / "gtnh-assets.json"
    if source.is_file():
        v1 = tmp_path / "v1"
        root = tmp_path / "v2"
        v0_to_v1(source, v1)
        v1_to_v2(v1, root)
    assets = CatalogStore(root).load()
    duplicates = sorted(name for name, count in Counter(mod.name for mod in assets.mods).items() if count > 1)

    assert duplicates == [], f"duplicate assets: {', '.join(duplicates)}"

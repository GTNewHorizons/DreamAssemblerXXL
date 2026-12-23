import pytest

from daxxl.assembler.exclusions import Exclusions
from daxxl.defs import Side
from daxxl.models.gtnh_modpack import GTNHModpack


@pytest.mark.parametrize("separator", ["/", "\\"])
def test_exclusions_match_archive_paths_with_either_separator(separator):
    rules = Exclusions(["config/blocked.cfg".replace("/", separator)])
    rules.append("scripts/private".replace("/", separator))
    rules.extend(["resourcepacks/disabled/*".replace("/", separator)])
    paths = (
        "config/blocked.cfg",
        "config/allowed.cfg",
        "scripts/private/main.zs",
        "scripts/private-copy/main.zs",
        "resourcepacks/disabled/textures/a.png",
        "resourcepacks/enabled/textures/a.png",
    )
    assert [path for path in paths if path not in rules] == [paths[1], paths[3], paths[5]]
    pack = GTNHModpack(client_exclusions=[r"config\blocked.cfg"])
    assert not pack.add_exclusion(Side.CLIENT, "config/blocked.cfg")
    assert pack.delete_exclusion(Side.CLIENT, "config/blocked.cfg")
    assert pack.add_exclusion(Side.CLIENT, r"config\new.cfg")
    assert pack.client_exclusions == ["config/new.cfg"]

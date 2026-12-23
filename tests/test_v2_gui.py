import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from daxxl.assembler import assembler_controller
from daxxl.exceptions import ReleaseNotFoundException
from daxxl.gui import gui
from daxxl.gui.modpack import release_list
from daxxl.models.gtnh_modpack import GTNHModpack
from daxxl.models.gtnh_release import parse_manifest
from daxxl.models.gtnh_version import GTNHVersion
from daxxl.models.mod_info import GTNHModInfo
from daxxl.release_controller import ReleaseController


def test_release_selection_waits_for_confirmed_save(monkeypatch):
    release_widget: Any = Mock()
    release_widget.modpack.get.return_value = "2.9.2"
    callback = Mock()
    monkeypatch.setattr(release_list.simpledialog, "askstring", lambda **_: "2.8.4")
    release_list.ReleaseList.btn_add_command(release_widget, callback)
    callback.assert_called_once_with("2.9.2", "2.8.4")
    release_widget.listbox.insert.assert_not_called()
    release_widget.set_loaded_version.assert_not_called()

    window: Any = Mock()
    save = AsyncMock(side_effect=ReleaseNotFoundException("Unknown previous version"))
    window.controller.add_gtnh_version = save
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    monkeypatch.setattr(gui, "showinfo", Mock())
    asyncio.run(gui.Window.add_gtnh_version(window, "2.9.2", "unknown"))
    error.assert_called_once_with("Cannot save release", "Unknown previous version")
    window.modpack_list_frame.populate_data.assert_not_called()
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_not_called()

    save.side_effect = None
    save.return_value = True
    releases = [Mock(version="2.9.2")]
    window.controller.get_releases = AsyncMock(return_value=releases)
    asyncio.run(gui.Window.add_gtnh_version(window, "2.9.2", "2.8.4"))
    window.modpack_list_frame.populate_data.assert_called_once_with(releases)
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_called_once_with("2.9.2")


def test_startup_shows_catalog_even_if_no_release_can_be_loaded(monkeypatch):
    controller = ReleaseController()
    assets = Mock(config=Mock(versions=[GTNHVersion(version_tag="1")]))
    mod = GTNHModInfo(name="Example", latest_version="1", versions=[GTNHVersion(version_tag="1")])
    assets.mods = [mod]
    assets.mods_by_id.return_value = {"example": mod}
    experimental = parse_manifest({"version": "experimental", "config": "1", "github_mods": {}, "external_mods": {"Automagy": "1"}})

    def get_release(name):
        if name == "2.8.4":
            raise ValueError("malformed")
        return experimental

    context = Mock(
        assets=assets,
        mod_pack=GTNHModpack(releases={"2.8.4", "experimental"}),
        release_service=Mock(get_release=get_release),
    )
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    window: Any = Mock(controller=controller)
    window.load_gtnh_version = lambda release, **kwargs: gui.Window.load_gtnh_version(window, release, **kwargs)
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    asyncio.run(gui.Window.load_initial_data(window))
    error.assert_called_once_with("Cannot load release", "experimental: external_mods: mod 'Automagy' not found")
    assert window.github_panel.populate_data.call_args.args[0].github_mod_list == ["Example"]
    window.external_mod_frame.populate_data.assert_called_once_with([])
    window.modpack_list_frame.populate_data.assert_called_once_with([experimental])
    window.modpack_list_frame.modpack_list.set_loaded_version.assert_not_called()
    assert not controller.version and not controller.github_mods and not controller.external_mods


def test_startup_explains_how_to_install_a_missing_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "ROOT_DIR", tmp_path)
    (tmp_path / "gtnh-assets.json").touch()
    window: Any = Mock(controller=Mock(get_repos=AsyncMock(side_effect=FileNotFoundError("Missing catalog/format.json"))))
    error = Mock()
    monkeypatch.setattr(gui, "showerror", error)
    asyncio.run(gui.Window.load_initial_data(window))
    assert error.call_args.args[0] == "Cannot load catalog"
    assert "daxxl.cli.catalog migrate" in error.call_args.args[1]


def test_release_list_uses_visibility_not_release_names(monkeypatch):
    controller = ReleaseController()
    releases = {
        "2.8.4": parse_manifest({"version": "2.8.4", "config": "1", "github_mods": {}, "external_mods": {}}),
        "2.9.0": parse_manifest({"version": "2.9.0", "config": "1", "schema_version": 2, "visible": False, "mods": {}}),
        "2.9.2": parse_manifest({"version": "2.9.2", "config": "1", "schema_version": 2, "visible": True, "mods": {}}),
    }
    context = Mock(mod_pack=GTNHModpack(releases=set(releases)), release_service=Mock(get_release=releases.get))
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    assert {release.version for release in asyncio.run(controller.get_releases())} == {"2.8.4", "2.9.2"}


def test_changelog_is_written_without_downloading_release_assets(tmp_path, monkeypatch):
    controller = ReleaseController(global_callback=Mock())
    controller.version = "2.9.1"
    controller.last_version = "2.9.0"
    controller.gtnh_config = "2.9.1"
    previous = parse_manifest({"version": "2.9.0", "config": "2.9.0", "github_mods": {}, "external_mods": {}})
    context = Mock(
        release_service=Mock(get_release=Mock(return_value=previous)),
        comparison=Mock(generate_changelog=Mock(return_value={"Example": ["Example changed"]})),
        downloader=Mock(download_release=AsyncMock(side_effect=AssertionError("Changelog must not download assets"))),
    )
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_DIR", tmp_path)

    asyncio.run(controller.generate_changelog())

    context.release_service.get_release.assert_called_once_with("2.9.0")
    current, baseline = context.comparison.generate_changelog.call_args.args
    assert current.version == "2.9.1" and baseline is previous
    context.downloader.download_release.assert_not_called()
    assert (tmp_path / "changelog from 2.9.0 to 2.9.1.md").read_text() == "Example changed\n"


@pytest.mark.parametrize("channel", ["daily", "experimental"])
def test_changelog_for_previous_release_does_not_replace_channel_changelog(tmp_path, monkeypatch, channel):
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_DIR", tmp_path)
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_DAILY_BUILDS_DIR", tmp_path)
    monkeypatch.setattr(assembler_controller, "RELEASE_CHANGELOG_EXPERIMENTAL_BUILDS_DIR", tmp_path)
    counter = Mock(get_last_successful_dev_build_id=Mock(return_value=10), get_dev_release_count=Mock(return_value=11))
    context = Mock(counter=counter, comparison=Mock(generate_changelog=Mock(side_effect=[{"Mod": ["Current"]}, {"Mod": ["Previous"]}])))
    controller = ReleaseController()
    controller.gtnh_config = "1"
    monkeypatch.setattr(controller, "get_context", AsyncMock(return_value=context))

    controller.version = channel
    asyncio.run(controller.generate_changelog())
    controller.version = f"previous_{channel}"
    asyncio.run(controller.generate_changelog())

    assert (tmp_path / f"changelog from {channel} 10 to 11.md").read_text(encoding="utf-8") == "Current\n"
    assert (tmp_path / f"changelog from None to previous_{channel}.md").read_text(encoding="utf-8") == "Previous\n"


def test_changelog_requires_a_loaded_release(monkeypatch):
    controller = ReleaseController()
    get_context = AsyncMock()
    monkeypatch.setattr(controller, "get_context", get_context)
    with pytest.raises(ReleaseNotFoundException, match="Load a release"):
        asyncio.run(controller.generate_changelog())
    get_context.assert_not_called()

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rolling_delta.py"
METADATA = "automated-builds-metadata"


def test_rolling_delta_checks_the_build_base(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo).decode().strip()

    def write(path, data):
        dest = repo / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    def delta(action):
        return subprocess.run([sys.executable, str(SCRIPT), action, "daily", str(tmp_path / "bundle")], cwd=repo, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.org")
    git("config", "user.name", "Test")
    write(".gitattributes", b"* text eol=lf\n")
    write("catalog/mods/mod.json", b"{}\n")
    write(f"{METADATA}/daily.json", b"{}\n")
    git("add", ".")
    git("commit", "-qm", "Base")
    base = git("rev-parse", "HEAD")
    write(f"{METADATA}/daily.json", b'{"latest":2}\n')
    write("catalog/versions/mod.jsonl", b'{"version_tag":"2"}\n')
    write("releases/changelogs/changelog from 2.8.4 to daily.md", b"New\n")
    assert delta("capture").returncode == 0
    other_manifest = "releases/manifests/experimental.json"
    write(other_manifest, b'{"version":"experimental"}\n')
    git("add", other_manifest)
    git("commit", "-qm", "Change the other channel", "--", other_manifest)
    accepted = tmp_path / "accepted"
    git("worktree", "add", "--detach", str(accepted), "HEAD")
    command = [sys.executable, str(SCRIPT), "apply", "daily", str(tmp_path / "bundle")]
    result = subprocess.run(command, cwd=accepted, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert (accepted / METADATA / "daily.json").read_bytes() == b'{"latest":2}\n'
    assert (accepted / "catalog" / "versions" / "mod.jsonl").is_file()
    assert (accepted / "releases" / "changelogs" / "changelog from 2.8.4 to daily.md").is_file()
    assert (accepted / other_manifest).read_bytes() == b'{"version":"experimental"}\n'
    write("catalog/mods/mod.json", b'{"side":"CLIENT"}\n')
    git("add", "catalog/mods/mod.json")
    git("commit", "-qm", "Change catalog", "--", "catalog/mods/mod.json")
    outdated = tmp_path / "outdated"
    git("worktree", "add", "--detach", str(outdated), "HEAD")
    result = subprocess.run(command, cwd=outdated, capture_output=True)
    assert result.returncode == 1
    assert b"rebuild from master" in result.stderr
    assert not (outdated / "catalog" / "versions").exists()

    untouched = tmp_path / "untouched"
    git("worktree", "add", "--detach", str(untouched), base)
    experimental_counter = f"{METADATA}/experimental.json"
    write(experimental_counter, b'{"latest":3}\n')
    git("add", experimental_counter)
    unrelated = subprocess.check_output(["git", "diff", "--cached", "--binary", "HEAD", "--", experimental_counter], cwd=repo)
    patch = tmp_path / "bundle" / "delta.patch"
    patch.write_bytes(patch.read_bytes() + unrelated)
    result = subprocess.run(command, cwd=untouched, capture_output=True)
    assert result.returncode == 1 and b"path outside daily" in result.stderr
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=untouched)

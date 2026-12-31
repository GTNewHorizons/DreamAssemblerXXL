import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TODAY = "2026-11-22+142"
ARTIFACT_ID = "101"
FAKE_GH = """\
import hashlib, json, os, sys
from pathlib import Path
assert sys.argv[1] == 'release'
operation, tag = sys.argv[2:4]
state = Path(os.environ['RELEASE_STATE'])
if operation == 'view':
    if not state.exists():
        sys.exit(1)
    assert '--json' in sys.argv and 'isDraft' in sys.argv
    print(json.dumps(json.loads(state.read_text())['draft']))
    sys.exit()
if operation == 'edit':
    release = json.loads(state.read_text())
    assert '--draft=false' in sys.argv and release['draft'] and len(release['assets']) == 6
    release['draft'] = False
    state.write_text(json.dumps(release))
    sys.exit()
assets = sys.argv[4:sys.argv.index('--repo')]
assert operation == ('upload' if state.exists() else 'create')
if operation == 'upload':
    assert '--clobber' in sys.argv and json.loads(state.read_text())['draft']
else:
    assert '--draft' in sys.argv
digests = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in assets}
with open(os.environ['RELEASE_CALLS'], 'a') as log:
    log.write(json.dumps([operation, tag, digests]) + '\\n')
fail = not state.exists()
state.write_text(json.dumps({'draft': True, 'assets': dict(list(digests.items())[:2]) if fail else digests}))
sys.exit(int(fail))
"""


def render(value, outputs):
    return re.sub(r"\$\{\{ (.*?) \}\}", lambda match: outputs[match[1]], value)


@pytest.mark.skipif(sys.platform != "linux", reason="Runs Linux workflow commands")
def test_rolling_diagnostics_do_not_gate_acceptance(tmp_path):
    workflow = yaml.safe_load((ROOT / ".github/workflows/modpack-test.yml").read_text())
    steps = [step for job in workflow["jobs"].values() for step in job["steps"]]
    media = next(step for step in steps if step.get("id") == "run-media")
    assert media["continue-on-error"]
    summary = next(step for step in steps if step.get("name") == "Upload test job summary")
    output, run = tmp_path / "summary", tmp_path / "run"
    run.mkdir()
    (run / "screenshot.mainmenu.png").touch()
    env = dict.fromkeys(summary["env"], "") | {
        "GITHUB_STEP_SUMMARY": str(output),
        "WORK_DIR": str(tmp_path),
        "RUN_MEDIA_URL": "https://example.test/artifacts/123",
    }
    subprocess.run(["bash", "-ec", render(summary["run"], {"matrix.java-version": "8"})], env=os.environ | env, check=True)
    text = output.read_text()
    assert "| Main menu | :white_check_mark: |" in text
    assert "| Joined server | :x: |" in text
    assert "[Download test media](https://example.test/artifacts/123)" in text


@pytest.mark.skipif(sys.platform != "linux", reason="Runs Linux workflow commands")
@pytest.mark.parametrize("channel", ["daily", "experimental"])
def test_retry_publishes_the_accepted_run_bundle(tmp_path, channel):
    jobs = yaml.safe_load((ROOT / f".github/workflows/{channel}-modpack-build.yml").read_text())["jobs"]
    build, accept, upload = (jobs[name] for name in ("build", "accept", "upload"))
    assert set(upload["needs"]) == {"build", "accept"}
    assert "!inputs.dry-run" in accept["if"]
    for job in (build, accept, upload):
        for step in job["steps"]:
            if step.get("id") == "release-changes":
                compile(step["run"], "release-changes", "exec")
            elif "run" in step:
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
    build_outputs = {"steps.date.outputs.today": TODAY, "steps.bundle.outputs.artifact-id": ARTIFACT_ID}
    runner_temp = tmp_path / "runner-temp"
    accept_inputs = {
        "needs.build.outputs.today": TODAY,
        "needs.build.outputs.bundle-id": render(build["outputs"]["bundle-id"], build_outputs),
        "runner.temp": str(runner_temp),
    }
    env = os.environ | {"GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

    def run(*args, cwd, **variables):
        return subprocess.run(args, cwd=cwd, env=env | variables, text=True, capture_output=True, check=True).stdout.strip()

    source, remote = tmp_path / "build", tmp_path / "remote"
    source.mkdir()
    run("git", "init", "-q", "-b", "master", cwd=source)
    run("git", "init", "-q", "--bare", "-b", "master", str(remote), cwd=tmp_path)
    run("git", "config", "user.name", "Local Test", cwd=source)
    run("git", "config", "user.email", "test@example.org", cwd=source)
    (source / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/rolling_delta.py", source / "scripts/rolling_delta.py")
    manifest = Path(f"releases/manifests/{channel}.json")
    (source / manifest).parent.mkdir(parents=True)
    (source / manifest).write_bytes(b'{"config":"before"}\n')
    run("git", "add", ".", cwd=source)
    run("git", "commit", "-qm", "Initial", cwd=source)
    run("git", "push", "-q", str(remote), "HEAD:master", cwd=source)
    accepted = tmp_path / "accepted"
    run("git", "clone", "-q", str(remote), str(accepted), cwd=tmp_path)

    (source / manifest).write_bytes(b'{"config":"accepted"}\n')
    (source / manifest.with_name(f"previous_{channel}.json")).write_bytes(b'{"config":"before"}\n')
    for suffix in ("server-java8.zip", "server-java17-26.zip", "mmcprism-java8.zip", "mmcprism-java17-26.zip", "android-java17-26.mrpack"):
        (source / f"GTNH-{channel}-{TODAY}-{suffix}").write_bytes(suffix.encode())
    run(sys.executable, "scripts/rolling_delta.py", "capture", channel, "build-delta", cwd=source)
    if channel == "daily":
        package = next(step for step in build["steps"] if step.get("name") == "Package manifest release asset")
        run("bash", "-ec", render(package["run"], build_outputs), cwd=source)

    bundle = tmp_path / ARTIFACT_ID
    bundle.mkdir()
    bundle_upload = next(step for step in build["steps"] if step.get("id") == "bundle")
    for path in render(bundle_upload["with"]["path"], build_outputs).splitlines():
        dest = bundle / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if (source / path).is_dir():
            shutil.copytree(source / path, dest)
        else:
            shutil.copyfile(source / path, dest)

    def download(job, outputs, workspace):
        args = next(step["with"] for step in job["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
        assert set(args) <= {"artifact-ids", "path"}
        destination = Path(render(args["path"], outputs)) if "path" in args else workspace
        shutil.copytree(tmp_path / render(args["artifact-ids"], outputs), destination, dirs_exist_ok=True)

    download(accept, accept_inputs, accepted)
    accept_step = next(step for step in accept["steps"] if step.get("id") == "accept")
    output_file = tmp_path / "accept-outputs"
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    rejected = tmp_path / "rejected"
    run("git", "clone", "-q", str(remote), str(rejected), cwd=tmp_path)
    with pytest.raises(subprocess.CalledProcessError, match="returned non-zero exit status"):
        run(
            "bash",
            "-ec",
            render(accept_step["run"], accept_inputs),
            cwd=rejected,
            GITHUB_OUTPUT=str(output_file),
            BUNDLE_ID=ARTIFACT_ID,
            RUNNER_TEMP=str(runner_temp),
        )
    assert not output_file.exists()
    assert run("git", "--git-dir", str(remote), "rev-parse", "master", cwd=tmp_path) == run("git", "rev-parse", "HEAD", cwd=accepted)
    hook.unlink()
    run(
        "bash",
        "-ec",
        render(accept_step["run"], accept_inputs),
        cwd=accepted,
        GITHUB_OUTPUT=str(output_file),
        BUNDLE_ID=render(accept_step["env"]["BUNDLE_ID"], accept_inputs),
        RUNNER_TEMP=str(runner_temp),
    )
    step_outputs = {f"steps.accept.outputs.{key}": value for key, _, value in (line.partition("=") for line in output_file.read_text().splitlines())}
    outputs = accept_inputs | {f"needs.accept.outputs.{key}": render(value, step_outputs) for key, value in accept["outputs"].items()}
    assert run("git", "--git-dir", str(remote), "rev-parse", "master", cwd=tmp_path) == outputs["needs.accept.outputs.commit"]

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n" + FAKE_GH)
    gh.chmod(0o755)
    publish_step = next((step for step in upload["steps"] if step.get("name") == "Publish daily release"), None)
    calls, state = tmp_path / "publication-calls", tmp_path / "release-state"
    artifacts = [render(step["with"]["path"], outputs) for step in upload["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert len(artifacts) == 6 and all(not step.get("uses", "").startswith("actions/checkout@") for step in upload["steps"])
    assert not any("rolling_delta.py" in step.get("run", "") or "zip -j" in step.get("run", "") for step in upload["steps"])

    def publication_attempt(attempt):
        workspace = tmp_path / f"upload-{attempt}"
        workspace.mkdir()
        record = upload["steps"][0]
        summary = workspace / "summary"
        run(
            "bash",
            "-ec",
            record["run"],
            cwd=workspace,
            GITHUB_STEP_SUMMARY=str(summary),
            **{key: render(value, outputs) for key, value in record["env"].items()},
        )
        assert outputs["needs.accept.outputs.commit"] in summary.read_text() and ARTIFACT_ID in summary.read_text()
        download(upload, outputs | {"needs.build.outputs.bundle-id": "102"} if attempt != 1 else outputs, workspace)
        digests = {path: hashlib.sha256((workspace / path).read_bytes()).hexdigest() for path in artifacts}
        if publish_step:
            metadata = outputs | {"github.run_number": "142", "github.run_id": "900", "github.server_url": "https://example.test", "github.repository": "repo"}
            result = subprocess.run(
                ["bash", "-ec", render(publish_step["run"], metadata)],
                cwd=workspace,
                env=env
                | {
                    "PATH": f"{bin_dir}:{env['PATH']}",
                    "TAG": f"daily-{TODAY}",
                    "RELEASE_REPOSITORY": "local/simulated",
                    "RELEASE_STATE": str(state),
                    "RELEASE_CALLS": str(calls),
                },
                capture_output=True,
            )
            if result.returncode:
                raise RuntimeError("simulated release upload failed")
        else:
            for index, (path, digest) in enumerate(digests.items()):
                with calls.open("a") as log:
                    log.write(json.dumps([path, digest]) + "\n")
                if attempt == 1 and index == 2:
                    raise RuntimeError("simulated Actions artifact upload failed")
        return digests

    with pytest.raises(RuntimeError, match="simulated"):
        publication_attempt(1)
    if publish_step:
        assert json.loads(state.read_text())["draft"]
    (accepted / manifest).write_bytes(b'{"config":"later"}\n')
    run("git", "-c", "user.name=Local Test", "-c", "user.email=test@example.org", "commit", "-qam", "Later master", cwd=accepted)
    run("git", "push", "-q", "origin", "HEAD:master", cwd=accepted)
    newer_master = run("git", "--git-dir", str(remote), "rev-parse", "master", cwd=tmp_path)
    assert newer_master != outputs["needs.accept.outputs.commit"]
    newer = tmp_path / "102"
    shutil.copytree(bundle, newer)
    (newer / manifest).write_bytes(b'{"config":"later"}\n')

    retried = publication_attempt(2)
    assert retried == {path: hashlib.sha256((bundle / path).read_bytes()).hexdigest() for path in artifacts}
    records = [json.loads(line) for line in calls.read_text().splitlines()]
    if publish_step:
        assert [row[:2] for row in records] == [["create", f"daily-{TODAY}"], ["upload", f"daily-{TODAY}"]]
        assert records[0][2] == records[1][2] and len(records[1][2]) == 6
        assert json.loads(state.read_text()) == {"draft": False, "assets": records[1][2]}
        assert publication_attempt(3) == retried
        assert len(calls.read_text().splitlines()) == 2
    else:
        assert dict(records[:3]) == dict(list(retried.items())[:3])
        assert dict(records[3:]) == retried

    bundle.rename(tmp_path / "expired")
    before_expiry = calls.read_bytes()
    with pytest.raises(FileNotFoundError):
        publication_attempt(4)
    assert calls.read_bytes() == before_expiry
    assert run("git", "--git-dir", str(remote), "rev-parse", "master", cwd=tmp_path) == newer_master

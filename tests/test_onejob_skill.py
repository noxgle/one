from __future__ import annotations

import importlib.util
import io
import json
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "one" / "resources" / "default_skills" / "onejob"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_todo_frontmatter_and_bundle_keep_github_secret_separate(tmp_path, monkeypatch):
    submit = _load_module("onejob_submit_test", SKILL_ROOT / "scripts" / "submit.py")
    todo = tmp_path / "TODO"
    todo.write_text(
        "---\n"
        "repo: https://github.com/acme/project\n"
        "base: main\n"
        "pull_request: true\n"
        "one_source: pypi\n"
        "one_version: 0.1.195\n"
        "---\n"
        "Implement the requested change.\n",
        encoding="utf-8",
    )
    config = tmp_path / "config"
    config.mkdir()
    (config / "auth.json").write_text('{"openai":{"api_key":"model-secret"}}', encoding="utf-8")
    monkeypatch.setenv("ONE_CODING_AGENT_DIR", str(config))
    monkeypatch.setenv("OPENAI_API_KEY", "env-model-secret")

    metadata, prompt = submit._parse_task(todo)
    archive_data = submit._bundle(metadata, prompt, "github_pat_PRIVATE123456789", "abc123")
    with tarfile.open(fileobj=io.BytesIO(archive_data), mode="r:gz") as archive:
        names = set(archive.getnames())
        assert "github-token" in names
        assert "config/auth.json" in names
        assert "config/provider-env.json" in names
        token = archive.extractfile("github-token")
        assert token is not None and token.read() == b"github_pat_PRIVATE123456789"
        provider_env_file = archive.extractfile("config/provider-env.json")
        assert provider_env_file is not None
        assert "env-model-secret" in provider_env_file.read().decode("utf-8")
        metadata_file = archive.extractfile("metadata.json")
        assert metadata_file is not None
        assert "github_pat_PRIVATE123456789" not in metadata_file.read().decode("utf-8")


def test_remote_runner_mounts_github_token_only_for_trusted_helpers():
    runner = (SKILL_ROOT / "scripts" / "remote_runner.sh").read_text(encoding="utf-8")
    worker_section = runner.split("# ONE receives task", 1)[1].split("set +e", 1)[0]
    assert "onejob-github-token" not in worker_section
    assert "PREPARE_MOUNTS+=(--mount" in runner
    assert "PUBLISH_MOUNTS=(" in runner
    assert "--mount \"type=bind,src=$JOB_DIR/github-token" in runner
    assert "src=$JOB_REPORT_DIR,dst=/tmp/onejob-reports" in runner
    assert "src=$REPORT_DIR,dst=/tmp/onejob-reports" not in runner
    publisher_section = runner.split("PUBLISH_MOUNTS=(", 1)[1].split("if ! docker run", 1)[0]
    assert "src=$PATCH_DIR,dst=/tmp/onejob-patches,readonly" in publisher_section
    assert "src=$JOB_DIR/workspace" not in publisher_section
i


def test_publisher_replays_patches_into_a_fresh_clone_without_worker_git_config():
    git_helper = (SKILL_ROOT / "scripts" / "git.py").read_text(encoding="utf-8")
    publisher = git_helper.split("def publish()", 1)[1].split("def main()", 1)[0]
    assert 'clone", "--branch", base' in publisher
    assert '"am", "--3way"' in publisher
    assert "WORKSPACE" not in publisher
    assert 'PATCHES.glob("*.patch")' in publisher


def test_worker_persists_finish_contract_as_text_report(tmp_path, monkeypatch):
    worker = _load_module("onejob_worker_test", SKILL_ROOT / "scripts" / "worker.py")
    task_file = tmp_path / "TODO.txt"
    task_file.write_text("Change the README.\n", encoding="utf-8")
    report_file = tmp_path / "reports" / "abc123.txt"
    monkeypatch.setattr(worker, "TASKFILE", task_file)
    monkeypatch.setattr(worker, "REPORT_FILE", report_file)
    monkeypatch.setenv("ONEJOB_ID", "abc123")
    monkeypatch.setattr(
        worker.subprocess,
        "run",
        lambda *args, **kwargs: worker.subprocess.CompletedProcess(
            args[0], 0, stdout=json.dumps({"summary": "Updated docs", "goalSuccess": True, "finished": True}), stderr=""
        ),
    )

    assert worker.main() == 0
    report = report_file.read_text(encoding="utf-8")
    assert "Job ID: abc123" in report
    assert "Status: succeeded" in report
    assert "Summary: Updated docs" in report
    assert report_file.stat().st_mode & 0o777 == 0o600


def test_export_helper_creates_patch_files_without_token(tmp_path, monkeypatch):
    git_helper = _load_module("onejob_git_test", SKILL_ROOT / "scripts" / "git.py")
    repository = tmp_path / "repo"
    patches = tmp_path / "patches"
    repository.mkdir()
    import subprocess

    def git(*args):
        subprocess.run(["git", *args], cwd=repository, check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repository / "README.md").write_text("base\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-m", "base")
    base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, check=True, capture_output=True, text=True).stdout.strip()
    git("update-ref", "refs/remotes/origin/main", base_sha)
    git("branch", "onejob/abc123")
    git("switch", "onejob/abc123")
    (repository / "README.md").write_text("updated\n", encoding="utf-8")
    git("commit", "-am", "update readme")

    monkeypatch.setattr(git_helper, "WORKSPACE", repository)
    monkeypatch.setattr(git_helper, "PATCHES", patches)
    monkeypatch.setattr(git_helper, "_metadata", lambda: {"branch": "onejob/abc123", "base": "main"})
    monkeypatch.setattr(git_helper, "_append_report", lambda _lines: None)

    assert git_helper.export_patches() == 0
    patch_files = sorted(patches.glob("*.patch"))
    assert len(patch_files) == 1
    assert "update readme" in patch_files[0].read_text(encoding="utf-8")

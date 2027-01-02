import argparse
from pathlib import Path
import re
import shutil
import subprocess

import yaml

from scripts.ci.run_selected_suites import RUNNER_SUITE_TEST_PATHS


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ROOT / ".github/workflows/publish-container.yml"
COMPOSE_PATH = ROOT / "docker-compose.nas.yml"
UPDATER_PATH = ROOT / "scripts/update_nas.sh"
RECOVERY_PATH = ROOT / "scripts/create_update_recovery.py"
CONTRACT_PATH = ROOT / "nas-deployment-contract.version"
CI_WORKFLOW_PATH = ROOT / ".github/workflows/ci.yml"
NAS_E2E_PATH = ROOT / "scripts/ci/nas_update_e2e.sh"


def _workflow() -> dict[str, object]:
    loaded = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def test_release_workflow_is_tag_only_and_uses_least_required_permissions():
    workflow = _workflow()

    assert workflow["on"] == {"push": {"tags": ["v*"]}}
    assert workflow["permissions"] == {
        "contents": "read",
        "checks": "read",
        "actions": "read",
        "packages": "write",
        "attestations": "write",
        "id-token": "write",
    }
    assert workflow["env"]["IMAGE_NAME"] == "ghcr.io/steven87090799/inktime"
    assert workflow["concurrency"]["cancel-in-progress"] is False
    installation = workflow["jobs"]["nas-installation"]
    assert installation["needs"] == "publish"
    assert installation["permissions"] == {"contents": "write"}


def test_nas_release_bundle_pins_image_without_source_or_private_data(tmp_path):
    from hashlib import sha256
    import json
    import zipfile
    from scripts.ci.package_nas_release import package_release

    commit, digest = "a" * 40, "sha256:" + "b" * 64
    archive = package_release("v2.1.1", commit, digest, tmp_path)
    with zipfile.ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == {"docker-compose.nas.yml", ".env.example", "FIRST_USE_CHECKLIST_ZH_TW.md", "NAS_TAG_DEPLOYMENT_ZH_TW.md", "release.json"}
        assert "INKTIME_IMAGE_TAG=v2.1.1" in bundle.read(".env.example").decode()
        assert "build:" not in bundle.read("docker-compose.nas.yml").decode()
        assert json.loads(bundle.read("release.json"))["digest"] == digest
        assert b"](../" not in bundle.read("FIRST_USE_CHECKLIST_ZH_TW.md")
    assert (tmp_path / "SHA256SUMS").read_text().split()[0] == sha256(archive.read_bytes()).hexdigest()
    first = archive.read_bytes()
    assert package_release("v2.1.1", commit, digest, tmp_path).read_bytes() == first


def test_release_workflow_pins_actions_and_preserves_release_identity():
    workflow = _workflow()
    publish = workflow["jobs"]["publish"]
    steps = publish["steps"]
    action_uses = [step["uses"] for step in steps if "uses" in step]

    assert action_uses
    assert all(re.search(r"@[0-9a-f]{40}$", action) for action in action_uses)
    release = next(step for step in steps if step.get("id") == "release")
    assert "origin/main" in release["run"]
    assert "git merge-base --is-ancestor" in release["run"]
    assert "tagged_commit" in release["run"]
    assert "^v(0|[1-9][0-9]*)" in release["run"]

    exact_head_gate = next(
        step for step in steps if step.get("name") == "Require successful exact-commit CI gates"
    )
    assert exact_head_gate["env"]["RELEASE_COMMIT"] == "${{ steps.release.outputs.commit }}"
    assert "repos/${GITHUB_REPOSITORY}/commits/${RELEASE_COMMIT}/check-runs" in exact_head_gate[
        "run"
    ]
    assert 'required_checks=("Repository gate" "Container security gate")' in exact_head_gate[
        "run"
    ]
    assert "completed:success" in exact_head_gate["run"]
    assert 'gh run download "$run_id"' in exact_head_gate["run"]
    assert "inktime-ci-provenance-$run_id" in exact_head_gate["run"]
    assert ".source_head_sha == $sha and .tested_sha == $sha" in exact_head_gate["run"]
    assert 'select(. == "full" or . == "impact")' in exact_head_gate["run"]
    assert publish["outputs"]["ci_mode"] == "${{ steps.ci_evidence.outputs.ci_mode }}"
    assert publish["outputs"]["ci_run_id"] == "${{ steps.ci_evidence.outputs.ci_run_id }}"
    assert steps.index(exact_head_gate) < steps.index(
        next(step for step in steps if step.get("name") == "Set up QEMU")
    )

    immutable = next(
        step for step in steps if step.get("id") == "existing"
    )
    assert "imagetools inspect" in immutable["run"]

    build = next(step for step in steps if step.get("id") == "push")
    assert build["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert build["with"]["push"] is True
    assert "INKTIME_GIT_REVISION=${{ steps.release.outputs.commit }}" in build["with"][
        "build-args"
    ]
    assert "INKTIME_BUILD_TIME=${{ steps.release.outputs.build_time }}" in build["with"][
        "build-args"
    ]


def test_stable_latest_alias_and_prerelease_boundary_are_explicit():
    workflow = _workflow()
    steps = workflow["jobs"]["publish"]["steps"]
    metadata = next(step for step in steps if step.get("id") == "metadata")
    tags = metadata["with"]["tags"]

    assert "type=raw,value=${{ steps.release.outputs.tag }}" in tags
    assert "type=sha,prefix=sha-" in tags
    assert "value=latest" not in tags
    guard = next(step for step in steps if step.get("id") == "alias")
    assert guard["if"] == "steps.release.outputs.stable == 'true'"
    assert "release_alias_guard.py" in guard["run"]
    assert workflow["concurrency"]["group"] == "inktime-container-release"
    labels = metadata["with"]["labels"]
    assert "io.inktime.nas-deployment-contract=${{ steps.release.outputs.deployment_contract }}" in labels
    assert CONTRACT_PATH.read_text(encoding="utf-8").strip() == "3"


def test_nas_compose_is_pull_only_and_keeps_data_and_photos_external():
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    services = compose["services"]

    assert set(services) == {"inktime-web", "inktime-worker", "inktime-scheduler"}
    for service in services.values():
        assert "build" not in service
        assert service["image"] == "${INKTIME_IMAGE_REF:-${INKTIME_IMAGE_REPOSITORY:-ghcr.io/steven87090799/inktime}:${INKTIME_IMAGE_TAG:-latest}}"
        assert service["pull_policy"] == "always"
        assert service["restart"] == "unless-stopped"
        assert service["read_only"] is True
        assert service["user"] == "10001:10001"
        volumes = {mount["target"]: mount for mount in service["volumes"]}
        assert volumes["/data"] == {
            "type": "bind",
            "source": "${INKTIME_DATA_PATH:?請在 NAS Compose 環境檔設定 INKTIME_DATA_PATH}",
            "target": "/data",
            "bind": {"create_host_path": False},
        }
        assert volumes["/photos"] == {
            "type": "bind",
            "source": "${INKTIME_PHOTO_PATH:?請在 NAS Compose 環境檔設定 INKTIME_PHOTO_PATH}",
            "target": "/photos",
            "read_only": True,
            "bind": {"create_host_path": False},
        }
        environment = service["environment"]
        assert environment["INKTIME_DATA_DIR"] == "/data"
        assert environment["INKTIME_DATABASE"] == "/data/inktime.db"
        assert environment["INKTIME_RELEASE_DIR"] == "/data/releases"
        assert environment["INKTIME_BACKUP_DIR"] == "/data/backups"
        assert environment["INKTIME_CACHE_DIR"] == "/data/cache"

    compose_text = COMPOSE_PATH.read_text(encoding="utf-8")
    env_example = (ROOT / ".env.nas.example").read_text(encoding="utf-8")
    assert "INKTIME_IMAGE_TAG:-latest" in compose_text
    assert "pull_policy: always" in compose_text
    assert "INKTIME_IMAGE_TAG=latest" in env_example
    assert "INKTIME_ALLOW_MUTABLE_IMAGE_TAG=0" in env_example


def test_nas_updater_pulls_before_no_build_recreate_and_never_deletes_volumes():
    updater = UPDATER_PATH.read_text(encoding="utf-8")

    assert "compose pull" in updater
    assert "compose up -d --no-build --pull never --remove-orphans --wait" in updater
    assert updater.index("compose pull") < updater.index("compose up -d --no-build")
    assert "docker image inspect" in updater
    assert "io.inktime.nas-deployment-contract" in updater
    assert "--initialize" in updater
    assert "--accept-path-change" in updater
    assert ".inktime-deployment-root" in updater
    assert ".inktime-update.lock" in updater
    assert "flock -n" in updater
    assert "realpath -e" in updater
    assert "paths_overlap" in updater
    assert "INKTIME_ALLOW_MUTABLE_IMAGE_TAG=1" in updater
    assert "create_update_recovery.py" in updater
    assert updater.index("create_update_recovery.py") < updater.index("compose up -d --no-build")
    assert "INKTIME_IMAGE_TAG" in updater
    assert "docker compose" in updater
    assert "unset \"$compose_environment_name\"" in updater
    assert "export INKTIME_IMAGE_TAG=\"$release_tag\"" in updater
    assert "compose config --environment" in updater
    assert "compose config --images" in updater
    assert "verify_compose_environment_value INKTIME_DATA_PATH" in updater
    assert "verify_compose_environment_value INKTIME_PHOTO_PATH" in updater
    assert "NAS-UPDATE-IDENTITY-001" in updater
    assert 'target=/source,readonly' in updater
    assert 'source=${recovery_dir},target=/recovery' in updater
    assert 'source=${data_path},target=/data' not in updater
    assert 'docker exec -i --user 10001:10001 "$web_container"' in updater
    assert "source_connection.backup(target_connection)" in updater
    assert "--staged-snapshot /recovery/.source-snapshot.sqlite3" in updater
    assert "--network none" in updater
    assert "--read-only" in updater
    assert "--security-opt no-new-privileges" in updater
    assert "--cap-drop ALL" in updater
    assert "down -v" not in updater
    assert "docker volume rm" not in updater
    assert "down " not in updater
    assert "rm -rf" not in updater
    assert ".env.nas" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()

    contract_path = "tests/unit/test_container_release_workflow.py"
    assert contract_path in RUNNER_SUITE_TEST_PATHS["ci_planner_contracts"]
    assert contract_path in RUNNER_SUITE_TEST_PATHS["ci_routing_contracts"]


def test_nas_recovery_invocation_accepts_original_contract_3_cli():
    updater = UPDATER_PATH.read_text(encoding="utf-8")
    command = updater.split("recovery_output=$(", 1)[1].split(") || {", 1)[0]
    image_id = "sha256:" + "b" * 64
    source_ref = "registry.example/inktime:v1.1.0"
    source_revision = "c" * 40
    shell = shutil.which("sh")
    assert shell, "Hosted NAS recovery invocation contract requires sh"
    result = subprocess.run(  # noqa: S603 -- repository-owned fragment, fixed fixtures and stubbed docker
        [shell, "-c", 'docker() { printf \'%s\\n\' "$@"; }\n' + command],
        env={
            "data_path": "/srv/data with spaces",
            "recovery_dir": "/srv/data with spaces/backups/recovery",
            "previous_image_ref": "registry.example/inktime:v1.0.0",
            "previous_image_digest": "sha256:" + "a" * 64,
            "target_image_ref": image_id,
            "target_source_ref": source_ref,
            "target_source_revision": source_revision,
            "deployment_contract": "3",
        },
        check=True, capture_output=True, text=True, timeout=30,
    )
    invocation = result.stdout.splitlines()
    helper_index = invocation.index("scripts/create_update_recovery.py")
    # This is the public CLI supported by contract-3 images before PR #159.
    legacy_parser = argparse.ArgumentParser(allow_abbrev=False)
    for option in (
        "--source-root", "--destination-root", "--staged-snapshot",
        "--previous-image-ref", "--previous-image-digest",
        "--target-image-ref", "--deployment-contract",
    ):
        legacy_parser.add_argument(option, required=True)
    parsed = legacy_parser.parse_args(invocation[helper_index + 1:])

    assert parsed.target_image_ref == image_id
    assert invocation[helper_index - 2:helper_index] == [image_id, "python"]
    assert f"INKTIME_UPDATE_TARGET_SOURCE_REF={source_ref}" in invocation[:helper_index]
    assert f"INKTIME_UPDATE_TARGET_SOURCE_REVISION={source_revision}" in invocation[:helper_index]
    assert "type=bind,source=/srv/data with spaces,target=/source,readonly" in invocation


def test_update_recovery_validates_staged_snapshot_and_excludes_payload_copies():
    recovery = RECOVERY_PATH.read_text(encoding="utf-8")

    assert 'if __package__ in {None, ""}' in recovery
    assert "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))" in recovery
    assert "BackupService" in recovery
    assert 'f"{path.as_uri()}?mode=ro"' in recovery
    assert "PRAGMA query_only = ON" in recovery
    assert "source_connection.backup(target_connection)" not in recovery
    assert "BackupService(Database(staged_snapshot), destination_root)" in recovery
    assert "--source-root" in recovery
    assert "--destination-root" in recovery
    assert "--staged-snapshot" in recovery
    assert "NAS-RECOVERY-SOURCE-RO-001" in recovery
    assert "NAS-RECOVERY-DEST-RW-001" in recovery
    assert "create(include_secrets=True)" in recovery
    assert "service.validate(archive)" in recovery
    assert "session.key" in recovery
    assert "0o600" in recovery
    assert "previous_image_digest" in recovery
    assert "database_schema_version" in recovery
    assert "backup_archive_sha256" in recovery
    assert "copytree" not in recovery
    assert "photo" not in recovery.casefold()
    assert "release" not in recovery.casefold()


def test_hosted_ci_runs_real_nas_updater_a_to_b_and_negative_safety_cases():
    workflow = yaml.safe_load(CI_WORKFLOW_PATH.read_text(encoding="utf-8"))
    job = workflow["jobs"]["nas-pull-only-update-e2e"]
    script = NAS_E2E_PATH.read_text(encoding="utf-8")

    assert job["needs"] == "changes"
    assert "run_nas_update_e2e" in job["if"]
    assert "registry:2.8.3@sha256:" in job["services"]["registry"]["image"]
    assert job["steps"][-1]["run"] == "scripts/ci/nas_update_e2e.sh"
    assert "build_push v1.0.0-ci-a" in script
    assert "build_push v1.0.0-ci-b" in script
    assert "run_updater --initialize v1.0.0-ci-a" in script
    assert '"$updater" v1.0.0-ci-b "$env_file"' in script
    assert 'assert_runtime_contract v1.0.0-ci-b "$image_b_id"' in script
    assert "NAS_RACE_TARGET=" in script
    assert "NAS-UPDATE-PATH-002" in script
    assert "NAS-UPDATE-PATH-006" in script
    assert "NAS-UPDATE-PATH-003" in script
    assert "NAS-UPDATE-MARKER-001" in script
    assert "NAS-UPDATE-CONTRACT-001" in script
    assert "NAS-UPDATE-TAG-001" in script
    assert "NAS-UPDATE-LOCK-002" in script
    assert "INKTIME_IMAGE_REPOSITORY=localhost:5000/ambient-wrong" in script
    assert "NAS-RECOVERY-SOURCE-RO-001" in script
    assert "v1.0.0-ci-recovery-fail" in script
    assert "container_ids_before" in script
    assert "photo_state_before" in script


def test_existing_release_resume_verifies_both_platform_identities():
    from scripts.ci.verify_existing_release import verify_existing_release
    import pytest

    digest = "sha256:" + "1" * 64
    manifests = [{"digest": "sha256:" + str(index) * 64, "platform": {"os": "linux", "architecture": architecture}}
                 for index, architecture in [(2, "amd64"), (3, "arm64")]]
    configs = {item["digest"]: {"os": "linux", "architecture": item["platform"]["architecture"],
        "config": {"Labels": {"org.opencontainers.image.revision": "commit", "org.opencontainers.image.version": "v1",
            "org.opencontainers.image.source": "source", "io.inktime.nas-deployment-contract": "3"}}} for item in manifests}
    kwargs = {"revision": "commit", "tag": "v1", "source": "source", "contract": "3", "load_config": configs.__getitem__}
    assert verify_existing_release({"digest": digest, "manifests": manifests}, **kwargs) == digest
    with pytest.raises(ValueError, match="missing"):
        verify_existing_release({"digest": digest, "manifests": manifests[:1]}, **kwargs)
    configs[manifests[1]["digest"]]["config"]["Labels"]["org.opencontainers.image.revision"] = "wrong"
    with pytest.raises(ValueError, match="identity differs"):
        verify_existing_release({"digest": digest, "manifests": manifests}, **kwargs)

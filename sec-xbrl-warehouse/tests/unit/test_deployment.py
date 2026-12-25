import os
import subprocess
from pathlib import Path

import pytest
import yaml


def test_container_connections_use_internal_ports():
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    for name in ("api", "worker"):
        assert services[name]["environment"]["XBRL_CLICKHOUSE_PORT"] == 8123
    assert services["api"]["environment"]["XBRL_API_PORT"] == 8080


@pytest.mark.skipif(os.name == "nt", reason="Compose init runs in a POSIX container")
@pytest.mark.parametrize("fail_step", ["", "alias", "mb", "anonymous"])
def test_bucket_setup_quotes_credentials_and_fails_closed(tmp_path, fail_step):
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    entrypoint = services["minio-init"]["entrypoint"]
    marker = tmp_path / "injected"
    password = f"password with spaces; touch {marker}; $(touch {marker})"
    # Exercise the actual Compose shell script, substituting a local mc function.
    script = """mc() {
        printf '%s\\n' "$@" >> "$CALLS"
        [ "$1" != "$FAIL_STEP" ]
    }
    """ + entrypoint[2].replace("$$", "$")
    calls = tmp_path / "calls"
    result = subprocess.run(
        [entrypoint[0], entrypoint[1], script],
        env={
            **os.environ,
            "CALLS": str(calls),
            "FAIL_STEP": fail_step,
            "MINIO_ROOT_USER": "test user",
            "MINIO_ROOT_PASSWORD": password,
            "XBRL_OBJECT_STORE_BUCKET": "test-bucket",
        },
        capture_output=True,
        text=True,
    )
    args = calls.read_text().splitlines()
    assert args[:6] == ["alias", "set", "local", "http://minio:9000", "test user", password]
    assert not marker.exists()
    assert (result.returncode != 0) == bool(fail_step)
    if fail_step == "alias":
        assert "mb" not in args
    if fail_step in {"alias", "mb"}:
        assert "anonymous" not in args
    for name in ("api", "worker"):
        assert (
            services[name]["depends_on"]["minio-init"]["condition"]
            == "service_completed_successfully"
        )


def test_api_environment_excludes_writer_and_object_store_secrets():
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    api = services["api"]
    assert "env_file" not in api
    assert "XBRL_OBJECT_STORE_ENDPOINT" not in api["environment"]
    assert "POSTGRES_PASSWORD" not in api["environment"]["XBRL_POSTGRES_DSN"]
    assert "XBRL_CLICKHOUSE_PASSWORD" not in api["environment"]
    assert api["logging"]["options"]["max-file"] == "3"


def test_workers_use_least_privilege_identities_and_parse_has_no_internet():
    config = yaml.safe_load(Path("docker-compose.yml").read_text())
    services = config["services"]
    for name in ("worker", "worker-parse"):
        environment = services[name]["environment"]
        assert environment["XBRL_POSTGRES_DSN"].startswith("postgresql+asyncpg://xbrl_worker:")
        assert environment["XBRL_CLICKHOUSE_USERNAME"] == "xbrl_writer"
        assert environment["XBRL_OBJECT_STORE_ACCESS_KEY"].startswith("${XBRL_WORKER_")
        # `.env` holds owner and root credentials; the workers' environment blanks them.
        for secret in ("POSTGRES_PASSWORD", "CLICKHOUSE_PASSWORD", "MINIO_ROOT_PASSWORD"):
            assert environment[secret] == ""
    assert services["worker-parse"]["networks"] == ["backend"]
    assert config["networks"]["backend"]["internal"] is True
    assert "env_file" in services["admin"] and services["admin"]["profiles"] == ["admin"]
    init = services["minio-init"]["entrypoint"][2]
    assert "mc version enable" in init
    assert '"Action":["s3:DeleteObject"]' in init
    assert "/bronze/*/filings/*/*/packages/sha256=*/package.zip" in init
    assert "s3:DeleteObjectVersion" not in init


@pytest.mark.skipif(os.name == "nt", reason="Compose init runs in a POSIX container")
@pytest.mark.parametrize("retain", ["true", "false"])
def test_minio_source_delete_policy_is_opt_in_and_limited(tmp_path, retain):
    import json

    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    init = services["minio-init"]["entrypoint"][2]
    script = init[init.index('policy="$$(mktemp)"') : init.index("mc admin policy create")].replace(
        "$$", "$"
    )
    result = subprocess.run(
        ["sh", "-ec", script + '\ncat "$policy"\nrm "$policy"'],
        env={
            **os.environ,
            "TMPDIR": str(tmp_path),
            "XBRL_OBJECT_STORE_BUCKET": "test-bucket",
            "XBRL_RETAIN_FILING_SOURCE_FILES": retain,
        },
        capture_output=True,
        text=True,
        check=True,
    )
    policy = json.loads(result.stdout)
    deletes = [
        statement for statement in policy["Statement"] if "s3:DeleteObject" in statement["Action"]
    ]
    assert len(deletes) == (0 if retain == "true" else 1)
    if deletes:
        assert deletes[0]["Resource"] == [
            "arn:aws:s3:::test-bucket/bronze/*/filings/*/*/packages/sha256=*/package.zip"
        ]


def test_containers_use_readonly_rootfs_and_narrow_clickhouse_api_grants():
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    for name in ("api", "worker", "worker-parse", "admin"):
        assert services[name]["read_only"] is True
        assert "/tmp" in services[name]["tmpfs"]
    assert "/app/data" in services["api"]["tmpfs"]

    provision = Path("ops/provision/provision_identities.sh").read_text(encoding="utf-8")
    assert "REVOKE SELECT ON ${db}.* FROM xbrl_api;" in provision
    assert "GRANT SELECT ON ${db}.* TO xbrl_api;" not in provision
    for relation in (
        "v_xbrl_facts_latest",
        "v_canonical_facts_latest",
        "metric_series",
        "companies",
    ):
        assert f"GRANT SELECT ON ${{db}}.{relation} TO xbrl_api;" in provision
    assert "sec_numeric_facts TO xbrl_api" not in provision


def test_gdrive_compose_override_and_arelle_secret_scrubbing():
    from sec_xbrl_warehouse.config import Settings
    from sec_xbrl_warehouse.infrastructure.xbrl.arelle_adapter import (
        _CHILD_SECRET_ENV,
        child_settings,
    )

    override_raw = Path("docker-compose.gdrive.yml").read_text(encoding="utf-8")
    # PyYAML does not know Compose's `!override` tag; strip it for structural checks.
    override = yaml.safe_load(override_raw.replace("!override", ""))["services"]
    assert override["minio"]["profiles"] == ["minio-disabled"]
    assert override["minio-init"]["profiles"] == ["minio-disabled"]
    for name in ("worker", "worker-parse"):
        assert override[name]["environment"]["XBRL_OBJECT_STORE_BACKEND"] == "gdrive"
        assert override[name]["environment"]["XBRL_GDRIVE_PACKAGE_ONLY_DELETE"] == "true"
        assert "minio" not in override[name]["depends_on"]
    assert "minio" not in override["api"]["depends_on"]
    assert "environment" not in override["api"]

    scrubbed = child_settings(
        Settings(
            _env_file=None,
            env="test",
            object_store_backend="gdrive",
            gdrive_root_folder_id="folder_123",
            gdrive_client_id="cid",
            gdrive_client_secret="csec",
            gdrive_refresh_token="rtok",
            gdrive_service_account_file=Path("sa.json"),
        )
    )
    assert scrubbed.gdrive_root_folder_id is None
    assert scrubbed.gdrive_client_id is None
    assert scrubbed.gdrive_client_secret is None
    assert scrubbed.gdrive_refresh_token is None
    assert scrubbed.gdrive_service_account_file is None
    for env_name in (
        "XBRL_GDRIVE_CLIENT_SECRET",
        "XBRL_GDRIVE_REFRESH_TOKEN",
        "XBRL_GDRIVE_SERVICE_ACCOUNT_FILE",
    ):
        assert _CHILD_SECRET_ENV.search(env_name) is not None

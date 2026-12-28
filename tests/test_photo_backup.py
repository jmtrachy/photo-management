import json
import os
import subprocess
import sys
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from photo_backup_stack import PhotoBackupStack, originals_backup_bucket_name
from photo_management_stack import PhotoManagementStack

REPO = Path(__file__).parent.parent
ACCOUNT = "111122223333"
BACKUP_BUCKET = originals_backup_bucket_name(ACCOUNT)


def _app(tmp_path_factory):
    return cdk.App(outdir=str(tmp_path_factory.mktemp("cdk")))


@pytest.fixture(scope="module")
def main_template(tmp_path_factory):
    return Template.from_stack(
        PhotoManagementStack(
            _app(tmp_path_factory),
            "TestStack",
            originals_backup_bucket_name=BACKUP_BUCKET,
        )
    )


@pytest.fixture(scope="module")
def staging_template(tmp_path_factory):
    return Template.from_stack(
        PhotoManagementStack(_app(tmp_path_factory), "TestStack")
    )


@pytest.fixture(scope="module")
def backup_template(tmp_path_factory):
    return Template.from_stack(
        PhotoBackupStack(
            _app(tmp_path_factory),
            "TestBackupStack",
            env=cdk.Environment(account=ACCOUNT, region="us-east-2"),
        )
    )


def _bucket(template):
    (bucket,) = template.find_resources("AWS::S3::Bucket").values()
    return bucket


def _lifecycle_rules(template):
    return _bucket(template)["Properties"]["LifecycleConfiguration"]["Rules"]


def _covers_originals(rule):
    prefix = rule.get("Prefix", "")
    return "originals/".startswith(prefix) or prefix.startswith("originals/")


@pytest.mark.parametrize(
    "template_name", ["main_template", "staging_template", "backup_template"]
)
def test_no_rule_ever_expires_a_current_original(template_name, request):
    rules = _lifecycle_rules(request.getfixturevalue(template_name))
    covering = [r for r in rules if _covers_originals(r)]
    assert covering
    for rule in covering:
        assert "ExpirationInDays" not in rule
        assert "ExpirationDate" not in rule


def test_deleted_files_recovery_window_in_main_bucket(main_template):
    windows = {
        r["Prefix"]: r["NoncurrentVersionExpiration"]["NoncurrentDays"]
        for r in _lifecycle_rules(main_template)
    }
    # No bucket-wide rule: it would override the 90 days with a shorter one.
    assert windows == {"originals/": 90, "derivatives/": 30, "zips/": 30}


def test_only_originals_are_replicated_to_deep_archive(main_template):
    config = _bucket(main_template)["Properties"]["ReplicationConfiguration"]
    (rule,) = config["Rules"]
    assert rule["Status"] == "Enabled"
    assert rule["Filter"] == {"Prefix": "originals/"}
    assert rule["DeleteMarkerReplication"] == {"Status": "Enabled"}
    assert rule["Destination"]["StorageClass"] == "DEEP_ARCHIVE"
    assert BACKUP_BUCKET in str(rule["Destination"]["Bucket"])


def test_backup_bucket_is_private_versioned_and_retained(backup_template):
    bucket = _bucket(backup_template)
    assert bucket["DeletionPolicy"] == "Retain"
    assert bucket["UpdateReplacePolicy"] == "Retain"
    props = bucket["Properties"]
    assert props["BucketName"] == BACKUP_BUCKET
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    assert all(props["PublicAccessBlockConfiguration"].values())
    assert len(props["PublicAccessBlockConfiguration"]) == 4
    assert "BucketEncryption" in props


def test_backup_bucket_keeps_deleted_files_180_days(backup_template):
    (rule,) = _lifecycle_rules(backup_template)
    assert rule["NoncurrentVersionExpiration"] == {"NoncurrentDays": 180}
    assert "ExpiredObjectDeleteMarker" not in rule


def test_replication_is_off_without_a_backup_bucket(staging_template):
    assert "ReplicationConfiguration" not in _bucket(staging_template)["Properties"]
    assert "BatchReplicationRole" not in str(
        staging_template.find_resources("AWS::IAM::Role").keys()
    )


def test_batch_role_can_only_start_replication_of_originals(main_template):
    roles = main_template.find_resources("AWS::IAM::Role")
    (role,) = [v for k, v in roles.items() if k.startswith("BatchReplicationRole")]
    (trust,) = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "batchoperations.s3.amazonaws.com"}

    policies = main_template.find_resources("AWS::IAM::Policy")
    (policy,) = [v for k, v in policies.items() if k.startswith("BatchReplicationRole")]
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    objects, bucket = statements
    assert objects["Action"] == "s3:InitiateReplication"
    assert "/originals/*" in str(objects["Resource"])
    assert bucket["Action"] == [
        "s3:GetReplicationConfiguration",
        "s3:PutInventoryConfiguration",
    ]


def test_app_replicates_production_only(tmp_path):
    """Run the real cdk_app.py, with the feature flags from cdk.json."""
    context = json.loads((REPO / "cdk.json").read_text())["context"]
    subprocess.run(
        [sys.executable, "cdk_app.py"],
        cwd=REPO,
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "CDK_DEFAULT_ACCOUNT": ACCOUNT,
            "CDK_DEFAULT_REGION": "us-west-2",
            "CDK_OUTDIR": str(tmp_path),
            "CDK_CONTEXT_JSON": json.dumps(context),
        },
    )

    def template(name):
        return json.loads((tmp_path / f"{name}.template.json").read_text())

    def buckets(name):
        resources = template(name)["Resources"].values()
        return [r["Properties"] for r in resources if r["Type"] == "AWS::S3::Bucket"]

    (backup,) = buckets("PhotoManagementBackupStack")
    (production,) = buckets("PhotoManagementStack")
    (staging,) = buckets("PhotoManagementStagingStack")
    destination = production["ReplicationConfiguration"]["Rules"][0]["Destination"]
    assert backup["BucketName"] in str(destination["Bucket"])
    assert "ReplicationConfiguration" not in staging
    # CDK's default is one fixed name per account, which can clash.
    assert "CDKReplicationRole" not in str(template("PhotoManagementStack"))

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from photo_backup_stack import PhotoBackupStack, originals_backup_bucket_name
from photo_management_stack import PhotoManagementStack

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


def test_replication_is_off_without_a_backup_bucket(staging_template):
    assert "ReplicationConfiguration" not in _bucket(staging_template)["Properties"]
    assert "BatchReplicationRole" not in str(
        staging_template.find_resources("AWS::IAM::Role").keys()
    )

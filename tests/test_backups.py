import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from photo_management_stack import PhotoManagementStack

BACKED_UP_TABLES = {
    "PhotosTable",
    "AlbumsTable",
    "MembershipsTable",
    "CollectionsTable",
    "CollectionAlbumsTable",
    "SharesTable",
    "AlbumStatsTableV2",
}


def _synth(tmp_path_factory, **kwargs):
    app = cdk.App(outdir=str(tmp_path_factory.mktemp("cdk")))
    stack = PhotoManagementStack(app, "TestStack", **kwargs)
    return stack, Template.from_stack(stack)


@pytest.fixture(scope="module")
def synthesized(tmp_path_factory):
    return _synth(tmp_path_factory)


def test_daily_backup_kept_90_days(synthesized):
    _, template = synthesized
    template.has_resource_properties(
        "AWS::Backup::BackupPlan",
        {
            "BackupPlan": {
                "BackupPlanRule": [
                    Match.object_like(
                        {
                            "ScheduleExpression": "cron(0 9 * * ? *)",
                            "Lifecycle": {"DeleteAfterDays": 90},
                        }
                    )
                ]
            }
        },
    )


def test_vault_survives_stack_deletion(synthesized):
    _, template = synthesized
    template.has_resource(
        "AWS::Backup::BackupVault",
        {"DeletionPolicy": "Retain", "UpdateReplacePolicy": "Retain"},
    )


def test_selection_references_every_table_except_login_tokens(synthesized):
    stack, template = synthesized
    (selection,) = template.find_resources("AWS::Backup::BackupSelection").values()
    resources = selection["Properties"]["BackupSelection"]["Resources"]

    def logical_id(name):
        return stack.get_logical_id(stack.node.find_child(name).node.default_child)

    # Each ARN must be built from a reference to the table, not a literal
    # name, so a replaced table stays covered.
    all_tables = set(template.find_resources("AWS::DynamoDB::Table"))
    selected = {t for t in all_tables for r in resources if f"'{t}'" in str(r)}

    assert len(resources) == len(BACKED_UP_TABLES)
    assert selected == {logical_id(name) for name in BACKED_UP_TABLES}
    # Fails when a new table is added without deciding whether to back it up.
    assert all_tables - selected == {logical_id("LoginTokensTable")}


def test_backups_can_be_disabled(tmp_path_factory):
    _, template = _synth(tmp_path_factory, enable_backups=False)
    template.resource_count_is("AWS::Backup::BackupVault", 0)
    template.resource_count_is("AWS::Backup::BackupPlan", 0)
    template.resource_count_is("AWS::Backup::BackupSelection", 0)

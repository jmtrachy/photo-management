#!/usr/bin/env python3
import os

import aws_cdk as cdk

from photo_backup_stack import (
    BACKUP_REGION,
    PhotoBackupStack,
    originals_backup_bucket_name,
)
from photo_management_stack import PhotoManagementStack

app = cdk.App()
env = cdk.Environment(
    account=os.environ["CDK_DEFAULT_ACCOUNT"],
    region=os.environ["CDK_DEFAULT_REGION"],
)
backup_stack = PhotoBackupStack(
    app,
    "PhotoManagementBackupStack",
    env=cdk.Environment(account=env.account, region=BACKUP_REGION),
)
photo_stack = PhotoManagementStack(
    app,
    "PhotoManagementStack",
    originals_backup_bucket_name=originals_backup_bucket_name(env.account),
    env=env,
)
# S3 rejects a replication rule whose destination bucket doesn't exist yet.
photo_stack.add_dependency(backup_stack)
PhotoManagementStack(
    app,
    "PhotoManagementStagingStack",
    subdomain="staging-photos",
    create_email_identity=False,
    enable_backups=False,
    env=env,
)
app.synth()

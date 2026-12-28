from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, aws_s3 as s3
from constructs import Construct

BACKUP_REGION = "us-east-2"


def originals_backup_bucket_name(account: str) -> str:
    """Fixed name, so the main stack can refer to a bucket in another region."""
    return f"photo-management-originals-backup-{account}"


class PhotoBackupStack(Stack):
    """Second copy of the original photos, in a different region from the app.

    PhotoManagementStack replicates originals/ into this bucket.
    """

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        bucket = s3.Bucket(
            self,
            "OriginalsBackupBucket",
            bucket_name=originals_backup_bucket_name(self.account),
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            versioned=True,
            # Only files already deleted from the main bucket ever expire. 180
            # days is also Deep Archive's minimum billing period. Leftover delete
            # markers are kept on purpose: a batch copy can bring a deleted
            # file's marker over before the file, and cleaning the marker up
            # in between would leave the deleted file as a current one.
            lifecycle_rules=[
                s3.LifecycleRule(
                    noncurrent_version_expiration=Duration.days(180),
                ),
            ],
            removal_policy=RemovalPolicy.RETAIN,
        )

        CfnOutput(self, "OriginalsBackupBucketName", value=bucket.bucket_name)

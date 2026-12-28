import os
import platform as _platform

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Size,
    Stack,
    aws_apigateway as apigw,
    aws_backup as backup,
    aws_certificatemanager as acm,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_dynamodb as dynamodb,
    aws_ecr_assets as ecr_assets,
    aws_events as events,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_route53 as route53,
    aws_route53_targets as route53_targets,
    aws_s3 as s3,
    aws_s3_notifications as s3n,
    aws_ses as ses,
    aws_ssm as ssm,
)
from constructs import Construct

COOKIE_SECRET_SSM_PARAM = "/photo-management/cookie-secret"
ROOT_DOMAIN = "jamestrachy.com"
FROM_EMAIL = f"noreply@{ROOT_DOMAIN}"
ADMIN_EMAILS = "jmtrachy@gmail.com,agentjimbo@gmail.com"


class PhotoManagementStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        subdomain: str = "photos",
        create_email_identity: bool = True,
        enable_backups: bool = True,
        originals_backup_bucket_name: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        custom_domain = f"{subdomain}.{ROOT_DOMAIN}"

        photos_table = dynamodb.Table(
            self,
            "PhotosTable",
            partition_key=dynamodb.Attribute(
                name="photo_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        photos_table.add_global_secondary_index(
            index_name="ByTakenAt",
            partition_key=dynamodb.Attribute(
                name="entity_type", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="taken_at", type=dynamodb.AttributeType.NUMBER
            ),
        )

        photos_table.add_global_secondary_index(
            index_name="BySha256",
            partition_key=dynamodb.Attribute(
                name="sha256", type=dynamodb.AttributeType.STRING
            ),
        )

        # Dashboard "Hot Photos" list. Every public photo view or download also
        # writes this index, so it carries only what the cards show (no exif).
        photos_table.add_global_secondary_index(
            index_name="ByViewCount",
            partition_key=dynamodb.Attribute(
                name="entity_type", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="view_count", type=dynamodb.AttributeType.NUMBER
            ),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=["taken_at", "download_count"],
        )

        albums_table = dynamodb.Table(
            self,
            "AlbumsTable",
            partition_key=dynamodb.Attribute(
                name="album_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        albums_table.add_global_secondary_index(
            index_name="ByCreatedAt",
            partition_key=dynamodb.Attribute(
                name="entity_type", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="created_at", type=dynamodb.AttributeType.NUMBER
            ),
        )

        # Dashboard "top viewed" list. view_count is rewritten on every public
        # album view, so each view also writes this index.
        albums_table.add_global_secondary_index(
            index_name="ByViewCount",
            partition_key=dynamodb.Attribute(
                name="entity_type", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="view_count", type=dynamodb.AttributeType.NUMBER
            ),
        )

        memberships_table = dynamodb.Table(
            self,
            "MembershipsTable",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        memberships_table.add_global_secondary_index(
            index_name="ByPhoto",
            partition_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
        )

        login_tokens_table = dynamodb.Table(
            self,
            "LoginTokensTable",
            partition_key=dynamodb.Attribute(
                name="token", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="expires_at",
        )

        collections_table = dynamodb.Table(
            self,
            "CollectionsTable",
            partition_key=dynamodb.Attribute(
                name="collection_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        collections_table.add_global_secondary_index(
            index_name="ByCreatedAt",
            partition_key=dynamodb.Attribute(
                name="entity_type", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="created_at", type=dynamodb.AttributeType.NUMBER
            ),
        )

        collection_albums_table = dynamodb.Table(
            self,
            "CollectionAlbumsTable",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        collection_albums_table.add_global_secondary_index(
            index_name="ByAlbum",
            partition_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
        )

        shares_table = dynamodb.Table(
            self,
            "SharesTable",
            partition_key=dynamodb.Attribute(
                name="share_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Logical id deliberately bumped to "V2" (rather than editing the
        # "AlbumStatsTable" resource in place) to force CloudFormation to
        # replace the whole table — delete the old one, create a fresh one —
        # instead of an in-place GSI swap that would leave the old
        # (date, album)-counter rows sitting unindexed alongside new-format
        # rows. See designs/STATS.md: the old rows are low-volume and not
        # worth migrating, so a clean replacement is simpler than a
        # coexistence period.
        album_stats_table = dynamodb.Table(
            self,
            "AlbumStatsTableV2",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )

        album_stats_table.add_global_secondary_index(
            index_name="ByAlbum",
            partition_key=dynamodb.Attribute(
                name="album_id", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="ts", type=dynamodb.AttributeType.NUMBER
            ),
        )

        # Login tokens are left out because they're short-lived. Any new table
        # holding data worth keeping has to be added to this list.
        if enable_backups:
            backup_vault = backup.BackupVault(
                self,
                "BackupVault",
                # Outlives the stack, so a destroy can't take the backups too.
                removal_policy=RemovalPolicy.RETAIN,
            )
            backup_plan = backup.BackupPlan(
                self, "BackupPlan", backup_vault=backup_vault
            )
            backup_plan.add_rule(
                backup.BackupPlanRule(
                    rule_name="Daily",
                    schedule_expression=events.Schedule.cron(hour="9", minute="0"),
                    delete_after=Duration.days(90),
                )
            )
            backup_plan.add_selection(
                "Tables",
                resources=[
                    backup.BackupResource.from_dynamo_db_table(table)
                    for table in (
                        photos_table,
                        albums_table,
                        memberships_table,
                        collections_table,
                        collection_albums_table,
                        shares_table,
                        album_stats_table,
                    )
                ],
            )
            CfnOutput(self, "BackupVaultName", value=backup_vault.backup_vault_name)

        # Second copy of the originals, in another region (photo_backup_stack.py).
        # Derivatives and zips are left out because they can be rebuilt.
        replication_rules = None
        if originals_backup_bucket_name:
            replication_rules = [
                s3.ReplicationRule(
                    id="originals-to-deep-archive",
                    destination=s3.Bucket.from_bucket_name(
                        self, "OriginalsBackupBucket", originals_backup_bucket_name
                    ),
                    filter=s3.Filter(prefix="originals/"),
                    storage_class=s3.StorageClass.DEEP_ARCHIVE,
                    delete_marker_replication=True,
                    priority=1,
                )
            ]

        photos_bucket = s3.Bucket(
            self,
            "PhotosBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            versioned=True,
            cors=[
                s3.CorsRule(
                    allowed_methods=[
                        s3.HttpMethods.PUT,
                        s3.HttpMethods.GET,
                        s3.HttpMethods.HEAD,
                    ],
                    allowed_origins=[f"https://{custom_domain}"],
                    allowed_headers=["*"],
                    exposed_headers=["ETag"],
                    max_age=3000,
                ),
            ],
            lifecycle_rules=[
                # Deleted originals stay recoverable as long as the database
                # backups do. One rule per prefix, because where rules overlap
                # S3 applies the shorter expiration. Never set `expiration` on
                # originals/: that would delete current photos.
                s3.LifecycleRule(
                    prefix="originals/",
                    noncurrent_version_expiration=Duration.days(90),
                ),
                s3.LifecycleRule(
                    prefix="derivatives/",
                    noncurrent_version_expiration=Duration.days(30),
                ),
                s3.LifecycleRule(
                    prefix="zips/",
                    expiration=Duration.days(180),
                    noncurrent_version_expiration=Duration.days(30),
                ),
            ],
            replication_rules=replication_rules,
            removal_policy=RemovalPolicy.RETAIN,
        )

        if originals_backup_bucket_name:
            # Replication only covers new uploads. This role is for the one-time
            # S3 Batch Replication job that copies existing originals (README).
            batch_role = iam.Role(
                self,
                "BatchReplicationRole",
                assumed_by=iam.ServicePrincipal("batchoperations.s3.amazonaws.com"),
            )
            batch_role.add_to_policy(
                iam.PolicyStatement(
                    actions=["s3:InitiateReplication"],
                    resources=[photos_bucket.arn_for_objects("originals/*")],
                )
            )
            batch_role.add_to_policy(
                iam.PolicyStatement(
                    actions=[
                        "s3:GetReplicationConfiguration",
                        "s3:PutInventoryConfiguration",
                    ],
                    resources=[photos_bucket.bucket_arn],
                )
            )
            CfnOutput(self, "BatchReplicationRoleArn", value=batch_role.role_arn)

        zone_id = ssm.StringParameter.value_for_string_parameter(
            self, "/platform/hosted-zone-id"
        )
        zone_name = ssm.StringParameter.value_for_string_parameter(
            self, "/platform/hosted-zone-name"
        )
        cert_arn = ssm.StringParameter.value_for_string_parameter(
            self, "/platform/wildcard-cert-arn"
        )

        zone = route53.PublicHostedZone.from_public_hosted_zone_attributes(
            self,
            "Zone",
            hosted_zone_id=zone_id,
            zone_name=zone_name,
        )

        email_identity = (
            ses.EmailIdentity(
                self,
                "EmailIdentity",
                identity=ses.Identity.public_hosted_zone(zone),
            )
            if create_email_identity
            else None
        )

        docker_dir = os.path.dirname(__file__) or "."

        is_arm = _platform.machine() == "arm64"
        arch = _lambda.Architecture.ARM_64 if is_arm else _lambda.Architecture.X86_64
        docker_platform = (
            ecr_assets.Platform.LINUX_ARM64 if is_arm else ecr_assets.Platform.LINUX_AMD64
        )

        fn = _lambda.DockerImageFunction(
            self,
            "PhotoManagementFunction",
            code=_lambda.DockerImageCode.from_image_asset(
                docker_dir, platform=docker_platform
            ),
            architecture=arch,
            memory_size=1024,
            timeout=Duration.minutes(5),
            ephemeral_storage_size=Size.mebibytes(4096),
            environment={
                "COOKIE_SECRET_SSM_PARAM": COOKIE_SECRET_SSM_PARAM,
                "LOGIN_TOKENS_TABLE": login_tokens_table.table_name,
                "PHOTOS_TABLE": photos_table.table_name,
                "ALBUMS_TABLE": albums_table.table_name,
                "MEMBERSHIPS_TABLE": memberships_table.table_name,
                "SHARES_TABLE": shares_table.table_name,
                "COLLECTIONS_TABLE": collections_table.table_name,
                "COLLECTION_ALBUMS_TABLE": collection_albums_table.table_name,
                "ALBUM_STATS_TABLE": album_stats_table.table_name,
                "PHOTOS_BUCKET": photos_bucket.bucket_name,
                "ADMIN_EMAILS": ADMIN_EMAILS,
                "FROM_EMAIL": FROM_EMAIL,
                "BASE_URL": f"https://{custom_domain}",
            },
        )

        login_tokens_table.grant_read_write_data(fn)
        photos_table.grant_read_write_data(fn)
        albums_table.grant_read_write_data(fn)
        memberships_table.grant_read_write_data(fn)
        shares_table.grant_read_write_data(fn)
        collections_table.grant_read_write_data(fn)
        collection_albums_table.grant_read_write_data(fn)
        album_stats_table.grant_read_write_data(fn)
        photos_bucket.grant_read_write(fn)

        derivatives_fn = _lambda.DockerImageFunction(
            self,
            "DerivativesFunction",
            code=_lambda.DockerImageCode.from_image_asset(
                docker_dir,
                file="Dockerfile.derivatives",
                platform=docker_platform,
            ),
            architecture=arch,
            memory_size=2048,
            timeout=Duration.minutes(2),
            environment={
                "PHOTOS_TABLE": photos_table.table_name,
                "PHOTOS_BUCKET": photos_bucket.bucket_name,
            },
        )

        photos_table.grant_write_data(derivatives_fn)
        photos_bucket.grant_read_write(derivatives_fn)

        photos_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            s3n.LambdaDestination(derivatives_fn),
            s3.NotificationKeyFilter(prefix="originals/"),
        )

        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:aws:ssm:{self.region}:{self.account}:parameter{COOKIE_SECRET_SSM_PARAM}"
                ],
            )
        )

        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ses:SendEmail", "ses:SendRawEmail"],
                resources=[
                    f"arn:aws:ses:{self.region}:{self.account}:identity/*"
                ],
            )
        )

        fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["lambda:InvokeFunction"],
                resources=[
                    f"arn:aws:lambda:{self.region}:{self.account}:function:*"
                ],
            )
        )

        api = apigw.LambdaRestApi(
            self,
            "PhotoManagementApi",
            handler=fn,
            # Needed so API Gateway correctly base64-decodes binary Lambda
            # responses (e.g. the collection-cards PDF) instead of mangling
            # them in transit. Every other download in this app goes through
            # a presigned S3 URL instead of a direct binary response body, so
            # this was never needed until now. "*/*" (not a narrower
            # ["application/pdf"]) matches Mangum's own recommended setup —
            # Mangum already flags each response as binary or not via
            # isBase64Encoded, so this only changes behavior for responses
            # Mangum itself marks as binary; existing JSON/HTML/JS responses
            # are unaffected.
            binary_media_types=["*/*"],
        )

        cf_cert = acm.Certificate.from_certificate_arn(self, "WildcardCert", cert_arn)

        derivatives_rewrite_fn = cloudfront.Function(
            self,
            "DerivativesPathRewrite",
            code=cloudfront.FunctionCode.from_inline(
                "function handler(event) {\n"
                "  var req = event.request;\n"
                "  if (req.uri.indexOf('/d/') === 0) {\n"
                "    req.uri = '/derivatives/' + req.uri.substring(3);\n"
                "  }\n"
                "  return req;\n"
                "}\n"
            ),
        )

        distribution = cloudfront.Distribution(
            self,
            "Distribution",
            domain_names=[custom_domain],
            certificate=cf_cert,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.HttpOrigin(
                    f"{api.rest_api_id}.execute-api.{self.region}.amazonaws.com",
                    origin_path=f"/{api.deployment_stage.stage_name}",
                ),
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            ),
            additional_behaviors={
                "/d/*": cloudfront.BehaviorOptions(
                    origin=origins.S3BucketOrigin.with_origin_access_control(
                        photos_bucket
                    ),
                    cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    function_associations=[
                        cloudfront.FunctionAssociation(
                            function=derivatives_rewrite_fn,
                            event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                        )
                    ],
                ),
            },
        )

        route53.ARecord(
            self,
            "AliasRecord",
            zone=zone,
            record_name=subdomain,
            target=route53.RecordTarget.from_alias(
                route53_targets.CloudFrontTarget(distribution)
            ),
        )

        CfnOutput(self, "ApiUrl", value=api.url)
        CfnOutput(self, "CustomUrl", value=f"https://{custom_domain}")
        CfnOutput(self, "PhotosBucketName", value=photos_bucket.bucket_name)
        CfnOutput(self, "PhotosTableName", value=photos_table.table_name)
        CfnOutput(self, "AlbumsTableName", value=albums_table.table_name)
        CfnOutput(self, "MembershipsTableName", value=memberships_table.table_name)
        CfnOutput(self, "SharesTableName", value=shares_table.table_name)
        CfnOutput(self, "CollectionsTableName", value=collections_table.table_name)
        CfnOutput(self, "CollectionAlbumsTableName", value=collection_albums_table.table_name)
        CfnOutput(self, "LoginTokensTableName", value=login_tokens_table.table_name)
        if email_identity is not None:
            CfnOutput(
                self, "EmailIdentityName", value=email_identity.email_identity_name
            )

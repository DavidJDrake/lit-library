import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Stack } from "aws-cdk-lib";
import { Construct } from "constructs";

export interface PublisherProps {
  booksBucket: s3.IBucket;
  siteBucket: s3.IBucket;
  backupBucket: s3.IBucket;
  distributionId: string;
  notifyFnArn: string;
  tableArns: string[];
}

const BOOK_PREFIXES = ["books/*", "models/*", "manifest/*"];

// Least-privilege publisher. No access key is created here: Jay creates it in the console and
// stores it in `pass` (aws/lit-publisher). Explicit Deny wins over any Allow, so even a policy
// added later cannot let this user destroy versions, bucket protections or Object Lock.
// Deliberately no grant* helpers (they add extra actions) and no iam:/s3:/* wildcards.
export class Publisher extends Construct {
  readonly user: iam.User;

  constructor(scope: Construct, id: string, props: PublisherProps) {
    super(scope, id);
    const { booksBucket: books, siteBucket: site, backupBucket: backup } = props;

    this.user = new iam.User(this, "User", { userName: "lit-publisher" });
    const allow = (actions: string[], resources: string[]) =>
      this.user.addToPolicy(new iam.PolicyStatement({ actions, resources }));

    // Books bucket: manifest, covers, book objects; restore reads versions.
    allow(["s3:ListBucket", "s3:ListBucketVersions"], [books.bucketArn]);
    // AbortMultipartUpload lets s3transfer clean up a failed or interrupted large upload.
    allow(["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject", "s3:AbortMultipartUpload"],
      BOOK_PREFIXES.map((p) => books.arnForObjects(p)));
    allow(["s3:DeleteObject"], BOOK_PREFIXES.map((p) => books.arnForObjects(p)));

    // Site and backup buckets: put/get/list only, no deletes.
    allow(["s3:ListBucket"], [site.bucketArn, backup.bucketArn]);
    allow(["s3:GetObject", "s3:PutObject"], [site.arnForObjects("*"), backup.arnForObjects("*")]);

    allow(["cloudfront:CreateInvalidation"],
      [`arn:aws:cloudfront::${Stack.of(this).account}:distribution/${props.distributionId}`]);
    allow(["lambda:InvokeFunction"], [props.notifyFnArn]);
    allow(["dynamodb:Scan"], props.tableArns);

    this.user.addToPolicy(new iam.PolicyStatement({
      effect: iam.Effect.DENY,
      actions: [
        "s3:DeleteObjectVersion", "s3:DeleteBucket", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration",
        "s3:PutBucketObjectLockConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy",
        "s3:PutObjectRetention", "s3:BypassGovernanceRetention",
      ],
      resources: ["*"],
    }));
  }
}

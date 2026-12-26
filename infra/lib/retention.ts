import { Duration } from "aws-cdk-lib";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { NodejsFunction } from "aws-cdk-lib/aws-lambda-nodejs";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";
import * as path from "node:path";

export interface RetentionTarget {
  bucket: s3.IBucket;
  /** Key prefixes to cover; empty means the whole bucket. */
  prefixes: string[];
}
export interface RetentionProps { targets: RetentionTarget[] }

// Weekly: pushes every current version's Object Lock retain-until out to now + 37 days,
// so a malicious delete cannot destroy the current library within 30 days.
// Deliberately no grantRead/grantReadWrite helpers (they add extra actions) and no delete actions.
export class Retention extends Construct {
  readonly fn: NodejsFunction;

  constructor(scope: Construct, id: string, props: RetentionProps) {
    super(scope, id);

    this.fn = new NodejsFunction(this, "Fn", {
      entry: path.join(__dirname, "../lambda/retention/index.ts"),
      runtime: lambda.Runtime.NODEJS_22_X,
      timeout: Duration.minutes(15),
      memorySize: 256,
      logRetention: logs.RetentionDays.ONE_MONTH,
      environment: {
        TARGETS: JSON.stringify(props.targets.map((t) => ({ bucket: t.bucket.bucketName, prefixes: t.prefixes }))),
      },
    });

    const buckets = props.targets.map((t) => t.bucket);
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["s3:ListBucketVersions", "s3:GetBucketObjectLockConfiguration"],
      resources: buckets.map((b) => b.bucketArn),
    }));
    this.fn.addToRolePolicy(new iam.PolicyStatement({
      actions: ["s3:GetObjectRetention", "s3:PutObjectRetention"],
      resources: buckets.map((b) => b.arnForObjects("*")),
    }));

    new events.Rule(this, "Weekly", {
      description: "Extend Object Lock retention on current versions",
      schedule: events.Schedule.rate(Duration.days(7)),
      targets: [new targets.LambdaFunction(this.fn)],
    });
  }
}

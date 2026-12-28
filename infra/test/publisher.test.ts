import { App, Stack } from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import * as s3 from "aws-cdk-lib/aws-s3";
import { describe, expect, it } from "vitest";
import { Publisher } from "../lib/publisher";

interface Statement { Action: string | string[]; Effect: string; Resource: unknown }

const DENY = [
  "s3:DeleteObjectVersion", "s3:DeleteBucket", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration",
  "s3:PutBucketObjectLockConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy",
  "s3:PutObjectRetention", "s3:BypassGovernanceRetention",
];

function synth() {
  const stack = new Stack(new App(), "Test", { env: { account: "123456789012", region: "us-east-1" } });
  const books = new s3.Bucket(stack, "Books");
  const site = new s3.Bucket(stack, "SiteB");
  const backup = new s3.Bucket(stack, "BackupB");
  new Publisher(stack, "Publisher", {
    booksBucket: books, siteBucket: site, backupBucket: backup,
    distributionId: "EDIST123",
    notifyFnArn: "arn:aws:lambda:us-east-1:123456789012:function:notify",
    tableArns: ["arn:aws:dynamodb:us-east-1:123456789012:table/a", "arn:aws:dynamodb:us-east-1:123456789012:table/b"],
  });
  const t = Template.fromStack(stack);
  const statements: Statement[] = Object.values(t.findResources("AWS::IAM::Policy"))
    .flatMap((p) => (p.Properties.PolicyDocument.Statement as Statement[]));
  return { t, statements };
}
const acts = (s: Statement) => (Array.isArray(s.Action) ? s.Action : [s.Action]);

describe("Publisher", () => {
  it("creates the lit-publisher user", () => {
    synth().t.hasResourceProperties("AWS::IAM::User", { UserName: "lit-publisher" });
  });

  it("denies DeleteObjectVersion and bucket configuration changes", () => {
    const denies = synth().statements.filter((s) => s.Effect === "Deny");
    expect(denies).toHaveLength(1);
    expect(denies[0].Resource).toBe("*");
    expect([...acts(denies[0])].sort()).toEqual([...DENY].sort());
  });

  it("has no access key resource", () => {
    synth().t.resourceCountIs("AWS::IAM::AccessKey", 0);
  });

  it("has no iam:*, s3:* or * action in any Allow statement", () => {
    for (const s of synth().statements.filter((x) => x.Effect === "Allow")) {
      for (const a of acts(s)) {
        expect(a).not.toContain("*");
        expect(a.startsWith("iam:")).toBe(false);
      }
    }
  });

  it("pins the full Allow set, grouped by resource", () => {
    const group = (s: Statement) => {
      const r = JSON.stringify(s.Resource);
      if (r.includes("distribution/")) return "cloudfront";
      if (r.includes(":function:")) return "lambda";
      if (r.includes(":table/")) return "dynamodb";
      if (r.includes("SiteB") || r.includes("BackupB")) return r.includes("/*") ? "site+backup-objects" : "site+backup-bucket";
      return r.includes("/*") ? "books-objects" : "books-bucket";
    };
    const merged: Record<string, string[]> = {};
    for (const s of synth().statements.filter((x) => x.Effect === "Allow")) {
      const k = group(s);
      merged[k] = [...(merged[k] ?? []), ...acts(s)].sort();
    }
    expect(merged).toEqual({
      "books-bucket": ["s3:ListBucket", "s3:ListBucketVersions"],
      "books-objects": [
        "s3:AbortMultipartUpload", "s3:DeleteObject", "s3:GetObject", "s3:GetObjectVersion", "s3:PutObject",
      ],
      "site+backup-bucket": ["s3:ListBucket"],
      "site+backup-objects": ["s3:GetObject", "s3:PutObject"],
      cloudfront: ["cloudfront:CreateInvalidation"],
      lambda: ["lambda:InvokeFunction"],
      dynamodb: ["dynamodb:Scan"],
    });
  });

  it("allows AbortMultipartUpload on the books, models and manifest prefixes only", () => {
    const ab = synth().statements.filter((s) => s.Effect === "Allow" && acts(s).includes("s3:AbortMultipartUpload"));
    expect(ab).toHaveLength(1);
    const res = JSON.stringify(ab[0].Resource);
    for (const p of ["books/*", "models/*", "manifest/*"]) expect(res).toContain(p);
    expect(res).not.toContain("SiteB");
    expect(res).not.toContain("BackupB");
  });

  it("allows DeleteObject only on the books, models and manifest prefixes", () => {
    const del = synth().statements.filter((s) => s.Effect === "Allow" && acts(s).includes("s3:DeleteObject"));
    expect(del).toHaveLength(1);
    const res = JSON.stringify(del[0].Resource);
    for (const p of ["books/*", "models/*", "manifest/*"]) expect(res).toContain(p);
    expect(res).not.toContain("SiteB");
    expect(res).not.toContain("BackupB");
    expect(JSON.parse(res)).toHaveLength(3);
  });

  it("allows invalidation only on the configured distribution", () => {
    const inv = synth().statements.filter((s) => acts(s).includes("cloudfront:CreateInvalidation"));
    expect(inv).toHaveLength(1);
    expect(JSON.stringify(inv[0].Resource)).toContain("distribution/EDIST123");
  });
});

import { App, CfnElement, Stack } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import * as s3 from "aws-cdk-lib/aws-s3";
import { describe, expect, it } from "vitest";
import { Retention } from "../lib/retention";

interface Statement { Action: string | string[]; Effect: string; Resource: unknown }

function synth() {
  const stack = new Stack(new App(), "Test", { env: { account: "123456789012", region: "us-east-1" } });
  const books = new s3.Bucket(stack, "Books");
  const backup = new s3.Bucket(stack, "BackupB");
  const other = new s3.Bucket(stack, "Other");
  const retention = new Retention(stack, "Retention", {
    targets: [
      { bucket: books, prefixes: ["books/", "models/", "manifest/"] },
      { bucket: backup, prefixes: [] },
    ],
  });
  return { t: Template.fromStack(stack), stack, books, backup, other, retention };
}

function statements(t: Template, stack: Stack, retention: Retention): Statement[] {
  const roleId = stack.getLogicalId(retention.fn.role!.node.defaultChild as CfnElement);
  const policies = Object.values(t.findResources("AWS::IAM::Policy")) as Array<{
    Properties: { PolicyDocument: { Statement: Statement[] }; Roles: Array<{ Ref: string }> };
  }>;
  const p = policies.find((x) => x.Properties.Roles.some((r) => r.Ref === roleId));
  if (!p) throw new Error("no policy");
  return p.Properties.PolicyDocument.Statement;
}
const actions = (s: Statement) => (Array.isArray(s.Action) ? s.Action : [s.Action]);

describe("Retention", () => {
  it("has a weekly rule targeting the function, Node 22, 15 minute timeout, TARGETS env", () => {
    const { t } = synth();
    t.hasResourceProperties("AWS::Events::Rule", { ScheduleExpression: "rate(7 days)", State: "ENABLED" });
    t.hasResourceProperties("AWS::Lambda::Function", {
      Runtime: "nodejs22.x",
      Timeout: 900,
      Environment: { Variables: Match.objectLike({ TARGETS: Match.anyValue() }) },
    });
  });

  it("grants only list/get/put retention, and no s3:Delete* or bypass", () => {
    const { t, stack, retention, books, backup, other } = synth();
    const st = statements(t, stack, retention);
    const all = st.flatMap(actions);
    expect(all).toContain("s3:ListBucketVersions");
    expect(all).toContain("s3:GetObjectRetention");
    expect(all).toContain("s3:PutObjectRetention");
    expect(all).toContain("s3:GetBucketObjectLockConfiguration");
    const allowed = new Set(["s3:ListBucketVersions", "s3:GetObjectRetention", "s3:PutObjectRetention", "s3:GetBucketObjectLockConfiguration",
      "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]);
    for (const a of all) {
      expect(a).not.toMatch(/^s3:Delete/);
      expect(a).not.toBe("s3:BypassGovernanceRetention");
      expect(a).not.toMatch(/\*/);
      expect(allowed.has(a), `unexpected action ${a}`).toBe(true);
    }
    const json = JSON.stringify(st);
    for (const b of [books, backup]) expect(json).toContain(stack.getLogicalId(b.node.defaultChild as CfnElement));
    expect(json).not.toContain(stack.getLogicalId(other.node.defaultChild as CfnElement));
  });
});

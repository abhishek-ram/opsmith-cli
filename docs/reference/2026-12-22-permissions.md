# Permissions for the Terraform state bucket

On AWS and GCP Opsmith keeps every Terraform module's state in a bucket in the account the
environment deploys into: one per app and account, named `opsmith-<app slug>-<account>` unless
`state_buckets` in `.opsmith/deployments.yml` names another. This page lists what the credentials
Opsmith runs with need for that bucket, on top of what they need for the infrastructure itself.

The bucket is created by the first run that writes to it. With a bucket created by someone else
and recorded in `state_buckets`, the create and configure permissions are not needed.

Without one of these, the run stops with `CLOUD_PERMISSION` (exit 5) before Terraform runs, and
the hint names the actions.

## AWS

| Action | On | Used for |
|--------|----|----------|
| `s3:CreateBucket` | the bucket | creating it, the first time a run writes |
| `s3:PutBucketVersioning` | the bucket | turning versioning on, which keeps every earlier state |
| `s3:PutEncryptionConfiguration` | the bucket | default encryption, SSE-S3 |
| `s3:PutBucketPublicAccessBlock` | the bucket | blocking every kind of public access |
| `s3:PutBucketTagging` | the bucket | tagging it `ManagedBy=Opsmith`, `App=<slug>` |
| `s3:GetBucketLocation` | the bucket | finding its region when `state_buckets` does not record it |
| `s3:ListBucket` | the bucket | finding whether it exists, and what state it holds |
| `s3:GetObject`, `s3:PutObject` | its objects | the state, the claim naming the project that owns it, and Terraform's lock file |
| `s3:DeleteObject` | its objects | releasing Terraform's lock, and deleting the state of modules `destroy` destroyed |

A policy granting exactly that, for every Opsmith bucket in the account:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "s3:CreateBucket",
        "s3:PutBucketVersioning",
        "s3:PutEncryptionConfiguration",
        "s3:PutBucketPublicAccessBlock",
        "s3:PutBucketTagging",
        "s3:GetBucketLocation",
        "s3:ListBucket"
      ],
      "Resource": "arn:aws:s3:::opsmith-*"
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::opsmith-*/*"
    }
  ]
}
```

Locking uses a lock file beside the state, which needs Terraform 1.10 or newer. There is no
DynamoDB table.

## GCP

| Permission | Used for |
|------------|----------|
| `storage.buckets.create` | creating the bucket, versioned, with uniform access, public access prevention enforced and labelled `managed-by=opsmith` |
| `storage.buckets.get` | finding whether it exists, and where |
| `storage.objects.create`, `storage.objects.get`, `storage.objects.list`, `storage.objects.delete` | the state, the claim, Terraform's lock, and deleting the state of modules `destroy` destroyed |

`roles/storage.admin` on the project grants all of them. Once the bucket exists,
`roles/storage.objectAdmin` on it is enough.

## Deleting the bucket

Opsmith never deletes the bucket. Deleting it yourself, once no environment of the app is left in
the account, needs `s3:DeleteBucket` and `s3:DeleteObjectVersion` on AWS, or
`storage.buckets.delete` on GCP, and its entry removed from `state_buckets`.

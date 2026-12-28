import time
from pathlib import Path



def publish_site(s3, bucket: str, out_dir: Path) -> int:
    count = 0
    catalog = out_dir / "catalog.json"
    if catalog.exists():
        s3.put_object(Bucket=bucket, Key="catalog.json",
                      Body=catalog.read_bytes(),
                      ContentType="application/json", CacheControl="no-cache")
        count += 1
    for cover in sorted((out_dir / "covers").glob("*.webp")):
        s3.put_object(Bucket=bucket, Key=f"covers/{cover.name}",
                      Body=cover.read_bytes(),
                      ContentType="image/webp",
                      CacheControl="public, max-age=31536000")
        count += 1
    return count


def invalidate_catalog(cf, distribution_id: str) -> None:
    if not distribution_id:
        return
    cf.create_invalidation(
        DistributionId=distribution_id,
        InvalidationBatch={
            "Paths": {"Quantity": 1, "Items": ["/catalog.json"]},
            "CallerReference": str(time.time()),
        },
    )

from ebook_indexer.publish import invalidate_catalog, publish_site


class FakeS3:
    def __init__(self):
        self.puts = []

    def put_object(self, **kwargs):
        self.puts.append(kwargs)


class FakeCloudFront:
    def __init__(self):
        self.invalidations = []

    def create_invalidation(self, DistributionId, InvalidationBatch):
        self.invalidations.append((DistributionId, InvalidationBatch))


def test_publish_site_uploads_catalog_and_covers(tmp_path):
    out = tmp_path / "out"
    (out / "covers").mkdir(parents=True)
    (out / "catalog.json").write_text("{}")
    (out / "covers" / "abc.webp").write_bytes(b"w")
    s3 = FakeS3()
    assert publish_site(s3, "site", out) == 2
    keys = {p["Key"]: p for p in s3.puts}
    assert keys["catalog.json"]["ContentType"] == "application/json"
    assert keys["catalog.json"]["CacheControl"] == "no-cache"
    assert keys["covers/abc.webp"]["ContentType"] == "image/webp"


def test_invalidate_catalog_noop_without_distribution():
    cf = FakeCloudFront()
    invalidate_catalog(cf, "")
    assert cf.invalidations == []
    invalidate_catalog(cf, "DIST123")
    dist_id, batch = cf.invalidations[0]
    assert dist_id == "DIST123"
    assert batch["Paths"]["Items"] == ["/catalog.json"]

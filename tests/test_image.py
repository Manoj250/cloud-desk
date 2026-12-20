from clouddesk import image


def test_sunshine_tag_is_a_valid_label():
    url = "https://github.com/x/y/releases/download/v2026.914.233613/sunshine.deb"
    assert image.sunshine_tag(url) == "2026-914-233613"
    assert image.sunshine_tag("https://example.com/sunshine.deb") == "unknown"


def test_fresh_image_is_not_stale():
    labels = {"cdesk-recipe": "abc", "cdesk-sunshine": "v1"}
    assert image.stale_reasons(labels, 3, "abc", "v1") == []


def test_stale_reasons():
    reasons = image.stale_reasons({"cdesk-recipe": "old", "cdesk-sunshine": "v0"}, 45, "new", "v1")
    assert len(reasons) == 3
    assert "45 days old" in reasons[0]


def test_resolve_choice(fake_gcloud):
    fake_gcloud.on(
        "compute",
        "images",
        "list",
        result=[
            {
                "name": "cdesk-desktop-old",
                "status": "READY",
                "creationTimestamp": "2026-01-01T00:00:00+00:00",
                "labels": {"managed-by": "cloud-desk"},
            },
            {
                "name": "cdesk-desktop-new",
                "status": "READY",
                "creationTimestamp": "2026-02-01T00:00:00+00:00",
                "labels": {"managed-by": "cloud-desk"},
            },
            {"name": "not-ours", "status": "READY", "creationTimestamp": "2026-03-01T00:00:00+00:00", "labels": {}},
        ],
    )
    assert image.resolve("p", "auto") == "cdesk-desktop-new"
    assert image.resolve("p", "none") is None
    assert image.resolve("p", "cdesk-desktop-old") == "cdesk-desktop-old"


def test_resolve_auto_without_images(fake_gcloud):
    fake_gcloud.on("compute", "images", "list", result=[])
    assert image.resolve("p", "auto") is None

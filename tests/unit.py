#!/usr/bin/env python3
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from recens_dev.apps import validate_descriptor
from recens_dev.database import db_names, pg_major
from recens_dev.ingress import nginx_config
from recens_dev.state import labels, new_installation_id, new_manifest
from recens_dev.util import RecensError, mask_url


def expect_error(fn, label: str) -> None:
    try:
        fn()
    except RecensError:
        return
    raise AssertionError(f"expected RecensError: {label}")


def main() -> int:
    descriptor = {
        "schema": 1,
        "slug": "sampleapp",
        "runtime": {"dockerfile": "Containerfile", "target": "runtime", "port": 3000, "health": "/health"},
        "lan": {"enabled": True},
        "database": {"required": True, "migrate": ["node", "db/migrate.js"], "schema_revision": "1"},
    }
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / "Containerfile").write_text("FROM scratch\n", encoding="utf-8")
        result = validate_descriptor(descriptor, d)
        assert result["slug"] == "sampleapp"
        assert result["runtime"]["port"] == 3000
        assert result["database"]["schema_revision"] == "1"
        for bad, label in (
            ({**descriptor, "slug": "Bad Slug"}, "slug"),
            ({**descriptor, "runtime": {**descriptor["runtime"], "user": "0:0"}}, "root user"),
            ({**descriptor, "runtime": {**descriptor["runtime"], "health": "health"}}, "health"),
            ({**descriptor, "database": {**descriptor["database"], "migrate": "node x"}}, "migrate"),
        ):
            expect_error(lambda bad=bad: validate_descriptor(bad, d), label)

    assert pg_major("docker.io/library/postgres:17-alpine") == 17
    expect_error(lambda: pg_major("docker.io/library/postgres:latest"), "unpinned major")
    assert db_names("foo")["test_name"] == "recens_foo_test"
    assert "***" in mask_url("postgresql://u:password@host/db")
    assert "password" not in mask_url("postgresql://u:password@host/db")
    conf = nginx_config("10.0.0.2", 3000)
    assert "proxy_pass http://10.0.0.2:3000;" in conf
    assert "listen 8080;" in conf

    manifest = new_manifest(new_installation_id())
    lm = labels(manifest, "testbox", slug="foo", iteration="abc")
    assert lm["io.recens-dev.installation"] == manifest["installation_id"]
    assert lm["io.recens-dev.app"] == "foo"

    print("unit checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

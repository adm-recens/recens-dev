#!/usr/bin/env python3
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from recens_dev import USER_GUIDE_URL, eventlog, leakguard, progress, providers, redaction
from recens_dev.apps import remove_app
from recens_dev.devbox import _container_has_provider_keys, open_session, work
from recens_dev.apps import validate_descriptor
from recens_dev.config import config_paths
from recens_dev.database import db_names, pg_major
from recens_dev.ingress import nginx_config
from recens_dev.state import labels, new_installation_id, new_manifest
from recens_dev.util import RecensError, mask_url, run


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

    # Event log paths/permissions, rotation, filtering, and redaction.
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        env_config = base / "config.json"
        paths = config_paths(
            config=str(env_config),
            state=str(base / "state"),
            projects_root=str(base / "projects"),
        )
        paths.ensure_state_dirs()
        log = eventlog.configure(paths, "test", ["recens", "test"])
        log.set_app("demo")
        sentinel = "fake-openrouter-sentinel-123456"
        old_env = os.environ.get("OPENROUTER_API_KEY")
        os.environ["OPENROUTER_API_KEY"] = sentinel
        try:
            redaction.register_secret(sentinel)
            log.emit(
                "action",
                message=f"leaked {sentinel}",
                data={"argv": ["podman", "run", "--env", f"OPENROUTER_API_KEY={sentinel}"], "note": sentinel},
            )
            # Failed command output containing a key must be redacted in errors and logs.
            proc_env = dict(os.environ)
            try:
                run(
                    [
                        sys.executable,
                        "-c",
                        "import os,sys; sys.stderr.write(os.environ['OPENROUTER_API_KEY']); sys.exit(3)",
                    ],
                    env=proc_env,
                    allow_provider_env=True,
                )
            except RecensError as exc:
                assert sentinel not in str(exc), "key leaked in error message"
            else:
                raise AssertionError("expected failed command")
            stripped = run(
                [sys.executable, "-c", "import os; print(os.environ.get('OPENROUTER_API_KEY', ''))"],
                env=proc_env,
            )
            assert stripped.stdout.decode().strip() == "", "provider key was not stripped from subprocess env"
            inherited = run(
                [sys.executable, "-c", "import os; print(os.environ.get('OPENROUTER_API_KEY', ''))"],
                env=proc_env,
                allow_provider_env=True,
            )
            assert inherited.stdout.decode().strip() == sentinel
            initial_raw = paths.log_file.read_text(encoding="utf-8")
            assert sentinel not in initial_raw, "key leaked into event log"
            assert "***" in initial_raw
            old_max = eventlog.MAX_BYTES
            eventlog.MAX_BYTES = 512
            try:
                for _ in range(40):
                    log.emit("action", message="x" * 200)
            finally:
                eventlog.MAX_BYTES = old_max
            log.emit("action", message=f"final {sentinel}")
            log.emit("action", app="other", message="other app final")
            log.finish("ok", 0)
            raw = "".join(
                path.read_text(encoding="utf-8", errors="replace")
                for path in eventlog.log_files(paths)
            )
            assert sentinel not in raw, "key leaked into event log"
            assert "***" in raw
            assert (paths.logs_dir.stat().st_mode & 0o777) == 0o700
            assert (paths.log_file.stat().st_mode & 0o777) == 0o600
            backups = sorted(paths.logs_dir.glob("events.jsonl.*"))
            assert backups and len(backups) <= eventlog.KEEP_BACKUPS, backups
            records = eventlog.read_events(paths, limit=1000, app="demo")
            assert records and all(item.get("app") == "demo" for item in records)
            filtered = eventlog.read_events(paths, limit=1000, app="other")
            assert len(filtered) == 1
            assert any("***" in eventlog.format_event(item) for item in records)
        finally:
            if old_env is None:
                os.environ.pop("OPENROUTER_API_KEY", None)
            else:
                os.environ["OPENROUTER_API_KEY"] = old_env
            eventlog.disable()
    assert "OPENROUTER_API_KEY=***" in redaction.safe_env_entry("OPENROUTER_API_KEY=secret")
    assert "user:***@" in redaction.redact_text("postgresql://user:password@host/db")
    fake_pattern_key = "sk-" + "or-" + "ABCDEFGHIJKLMNOPQRSTUV"
    assert "sk-or-" not in redaction.redact_text("token " + fake_pattern_key)

    # Progress rendering: only three lines on TTY; final block on non-TTY.
    non_tty = io.StringIO()
    p = progress.Progress(["one", "two"], stream=non_tty, interactive=False, past="started")
    p.begin(0)
    p.detail("one detail")
    p.begin(1)
    p.complete("one done", "two now", "next command")
    text = non_tty.getvalue()
    assert "1. Done -- one done" in text and "2. Now  -- two now" in text and "3. Next -- next command" in text
    assert "1/2 one" in text
    tty_out = io.StringIO()
    p = progress.Progress(["one", "two"], stream=tty_out, interactive=True, past="started")
    p.begin(0)
    p.begin(1)
    p.fail("recovery command")
    tty_text = tty_out.getvalue()
    assert "\x1b[3A" in tty_text and "FAILED" in tty_text and "recovery command" in tty_text
    progress.clear()

    # Provider env handling and leak scanning.
    fake_env = {
        "OPENROUTER_API_KEY": "fake-openrouter-sentinel-123",
        "GEMINI_API_KEY": "fake-gemini-sentinel-456",
        "PATH": os.environ.get("PATH", ""),
    }
    assert providers.present_labels(fake_env) == ["OpenRouter", "Google Gemini"]
    assert providers.present_slugs(fake_env) == ["openrouter", "gemini"]
    assert providers.sanitized_env(fake_env).get("OPENROUTER_API_KEY") is None
    assert providers.child_env(fake_env, include_provider=True)["GEMINI_API_KEY"] == "fake-gemini-sentinel-456"
    assert providers.provider_env_names_in_values(["OPENROUTER_API_KEY=x", "OTHER=y"]) == ["OPENROUTER_API_KEY"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "src").mkdir()
        (root / "src" / "leak.txt").write_text("key=fake-openrouter-sentinel-123\n", encoding="utf-8")
        hits = leakguard.scan_tree(root, ["fake-openrouter-sentinel-123"])
        assert hits == ["src/leak.txt"], hits
        (root / "pattern.txt").write_text("sk-" + "or-" + "ABCDEFGHIJKLMNOPQRSTUV\n", encoding="utf-8")
        assert "pattern.txt" in leakguard.scan_tree(root, [])
        desc_hits = leakguard.descriptor_secret_paths(
            {"runtime": {"env": {"TOKEN": "fake-gemini-sentinel-456"}}},
            ["fake-gemini-sentinel-456"],
        )
        assert desc_hits
        assert leakguard.format_leak_warning("demo", hits).count("leak.txt") == 1

    # Global harness rules: 3-5 lines, commit/push rule present, migration is additive.
    rules = (ROOT / "devbox" / "assets" / "harness-rules.md").read_text(encoding="utf-8").strip().splitlines()
    assert 3 <= len(rules) <= 5, len(rules)
    rules_text = "\n".join(rules).lower()
    assert "commit or push" in rules_text and "meaningful message" in rules_text and "never push" in rules_text
    spec = importlib.util.spec_from_file_location(
        "recens_config_migrate", ROOT / "devbox" / "recens-config-migrate.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory() as tmp:
        user = Path(tmp) / "opencode.json"
        seed = ROOT / "devbox" / "opencode.json"
        user.write_text(
            json.dumps(
                {
                    "model": "openrouter/deepseek/deepseek-v4-pro",
                    "skills": ["/custom"],
                    "instructions": ["/custom.md"],
                }
            ),
            encoding="utf-8",
        )
        module.migrate(user, seed)
        migrated = json.loads(user.read_text(encoding="utf-8"))
        assert "model" not in migrated
        assert "/custom" in migrated["skills"]
        for managed in (
            "/opt/opencode/skills/engineering",
            "/opt/opencode/skills/ponytail",
            "/opt/opencode/skills/ui",
            "/opt/opencode/node_modules/superpowers/skills",
        ):
            assert managed in migrated["skills"]
        assert len(migrated["plugin"]) == 3
        assert "/opt/opencode/plugins/caveman.js" in migrated["plugin"]
        assert "/opt/opencode/harness-rules.md" in migrated["instructions"]
        assert "/custom.md" in migrated["instructions"]
        user.write_text(json.dumps({"model": "google/custom-model"}), encoding="utf-8")
        module.migrate(user, seed)
        custom = json.loads(user.read_text(encoding="utf-8"))
        assert custom["model"] == "google/custom-model"
        seed_config = json.loads(seed.read_text(encoding="utf-8"))
        assert "model" not in seed_config
        assert seed_config.get("default_agent") == "plan"
        assert "plugins" not in seed_config
        assert len(seed_config["plugin"]) == 3
        assert "/opt/opencode/harness-rules.md" in seed_config["instructions"]
        assert len(seed_config["skills"]) == 4
        # Existing explicit default_agent choice is preserved; missing gets plan.
        user.write_text(json.dumps({"default_agent": "build"}), encoding="utf-8")
        module.migrate(user, seed)
        preserved = json.loads(user.read_text(encoding="utf-8"))
        assert preserved["default_agent"] == "build"
        user.write_text(json.dumps({"skills": []}), encoding="utf-8")
        module.migrate(user, seed)
        defaulted = json.loads(user.read_text(encoding="utf-8"))
        assert defaulted["default_agent"] == "plan"
        assert len(defaulted["skills"]) == 4
        assert len(defaulted["plugin"]) == 3
        # Legacy plugins key and custom entries are normalized/preserved.
        user.write_text(
            json.dumps(
                {
                    "plugins": ["/custom/legacy-plugin.js"],
                    "plugin": ["/custom/plugin.js"],
                    "skills": {
                        "paths": ["/custom/skill"],
                        "urls": ["https://example.invalid/skills.json"],
                    },
                }
            ),
            encoding="utf-8",
        )
        module.migrate(user, seed)
        normalized = json.loads(user.read_text(encoding="utf-8"))
        assert "plugins" not in normalized
        assert "/custom/legacy-plugin.js" in normalized["plugin"]
        assert "/custom/plugin.js" in normalized["plugin"]
        assert len(normalized["plugin"]) == 5
        assert "/custom/skill" in normalized["skills"]["paths"]
        assert len(normalized["skills"]["paths"]) == 5
        assert normalized["skills"]["urls"] == ["https://example.invalid/skills.json"]
        # Legacy plugins with no modern key must still be assigned to plugin.
        user.write_text(
            json.dumps({"plugins": ["/opt/opencode/plugins/caveman.js", "/opt/opencode/plugins/graphify.js", "/opt/opencode/node_modules/superpowers"]}),
            encoding="utf-8",
        )
        module.migrate(user, seed)
        only_legacy = json.loads(user.read_text(encoding="utf-8"))
        assert "plugins" not in only_legacy
        assert len(only_legacy["plugin"]) == 3

    # Descriptor rejects secret material when a provider key is present in the host env.
    secret_value = "fake-openrouter-sentinel-789"
    old_env = os.environ.get("OPENROUTER_API_KEY")
    os.environ["OPENROUTER_API_KEY"] = secret_value
    try:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "Containerfile").write_text("FROM scratch\n", encoding="utf-8")
            bad = {
                **descriptor,
                "runtime": {**descriptor["runtime"], "env": {"API_TOKEN": secret_value}},
            }
            expect_error(lambda: validate_descriptor(bad, d), "secret in descriptor")
    finally:
        if old_env is None:
            os.environ.pop("OPENROUTER_API_KEY", None)
        else:
            os.environ["OPENROUTER_API_KEY"] = old_env

    # Devbox rejects missing provider keys and detects old embedded keys.
    class FakePodman:
        def exists(self, kind, ref):
            return True

        def container_running(self, ref):
            return True

        def inspect(self, kind, ref):
            return {"Config": {"Env": ["OPENROUTER_API_KEY=old-value"]}}

        def run(self, args, **kwargs):
            from types import SimpleNamespace

            self.args = list(args)
            self.kwargs = kwargs
            return SimpleNamespace(returncode=0)

    with tempfile.TemporaryDirectory() as tmp:
        paths = config_paths(
            config=str(Path(tmp) / "config.json"),
            state=str(Path(tmp) / "state"),
            projects_root=str(Path(tmp) / "projects"),
        )
        fake = FakePodman()
        assert _container_has_provider_keys(fake, "devbox")
        fake.inspect = lambda kind, ref: {"Config": {"Env": ["PORT=3000"]}}
        assert not _container_has_provider_keys(fake, "devbox")
        manifest = {
            "apps": {"demo": {"slug": "demo", "path": "demo"}},
            "core": {"containers": {"devbox": {"id": "devbox"}}},
        }
        saved_env = {key: os.environ.pop(key) for key in providers.PROVIDER_ENV_VARS if key in os.environ}
        saved_in_devbox = os.environ.pop("RECENS_IN_DEVBOX", None)
        try:
            try:
                work(paths, manifest, {"apps": {}}, fake, "demo")
            except RecensError as exc:
                assert "no provider API key" in str(exc), str(exc)
            else:
                raise AssertionError("work should refuse without a provider key")
            try:
                open_session(paths, manifest, fake)
            except RecensError as exc:
                assert "no provider API key" in str(exc), str(exc)
            else:
                raise AssertionError("open should refuse without a provider key")
            os.environ["OPENROUTER_API_KEY"] = "open-path-test-sentinel"
            try:
                try:
                    open_session(paths, manifest, fake, "/tmp")
                except RecensError as exc:
                    assert "working directory must be inside the projects root" in str(exc), str(exc)
                else:
                    raise AssertionError("open should reject paths outside projects root")
                model = "openrouter/deepseek/deepseek-v4.1-flash-1214"
                assert open_session(paths, manifest, fake, model=model) == 0
                assert fake.args[-3:] == ["opencode", "--model", model], fake.args
                assert "--env" in fake.args and "OPENROUTER_API_KEY" in fake.args
                assert fake.kwargs.get("env", {}).get("OPENROUTER_API_KEY") == "open-path-test-sentinel"
            finally:
                os.environ.pop("OPENROUTER_API_KEY", None)
        finally:
            for key, value in saved_env.items():
                os.environ[key] = value
            if saved_in_devbox is not None:
                os.environ["RECENS_IN_DEVBOX"] = saved_in_devbox

    assert USER_GUIDE_URL.endswith("/docs/user-guide.md")

    # App removal: generated ingress config is always removed; purge also drops
    # app snapshots and app secrets, while non-purge preserves data/secrets.
    class RemovalPodman:
        def exists(self, kind, ref):
            return False

        def network_disconnect(self, name, container):
            pass

        def network_rm(self, ref):
            pass

        def volume_rm(self, ref):
            pass

        def image_labels(self, ref):
            return {}

        def exec_capture(self, container, argv, **kwargs):
            from types import SimpleNamespace

            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        paths = config_paths(
            config=str(base / "config.json"),
            state=str(base / "state"),
            projects_root=str(base / "projects"),
        )
        paths.ensure_state_dirs()

        def make_state():
            snapshot = paths.snapshots_dir / "demo-pre.dump"
            snapshot.write_bytes(b"dump")
            generated = paths.generated_dir / "ingress-demo.conf"
            generated.write_text("conf\n", encoding="utf-8")
            manifest = {
                "installation_id": "inst",
                "core": {"containers": {"postgres": {"id": "pg"}}},
                "apps": {
                    "demo": {
                        "slug": "demo",
                        "db": {
                            "dev_name": "recens_demo_dev",
                            "dev_role": "recens_demo_dev",
                            "test_name": "recens_demo_test",
                            "test_role": "recens_demo_test",
                        },
                        "iterations": {},
                        "resources": {},
                    }
                },
            }
            secrets = {"schema": 1, "installation_id": "inst", "postgres_password": "pw", "apps": {"demo": {"dev_password": "x", "test_password": "y"}}}
            return manifest, secrets, snapshot, generated

        fake_remove = RemovalPodman()
        manifest, secrets, snapshot, generated = make_state()
        remove_app(paths, manifest, secrets, fake_remove, "demo", purge=False)
        assert not generated.exists(), "generated ingress config survived app remove"
        assert snapshot.exists(), "non-purge removed app snapshots"
        assert "demo" in secrets["apps"], "non-purge removed app secrets"
        assert "demo" not in manifest["apps"]

        manifest, secrets, snapshot, generated = make_state()
        remove_app(paths, manifest, secrets, fake_remove, "demo", purge=True)
        assert not generated.exists(), "purge left generated ingress config"
        assert not snapshot.exists(), "purge left app snapshot"
        assert "demo" not in secrets["apps"], "purge left app secrets"
        assert "demo" not in manifest["apps"]

    from recens_dev import __version__
    assert __version__ == "0.1.4", __version__

    print("unit checks passed")
    return 0



if __name__ == "__main__":
    raise SystemExit(main())

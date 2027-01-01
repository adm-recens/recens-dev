#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from recens_dev import USER_GUIDE_URL, images, providers
from recens_dev.ingress import host_default_gateway, probe_egress
from recens_dev.network import host_http_ok, host_python_json
from recens_dev.podman import Podman
from recens_dev.state import resource_name

MARKER = ".recens-integration-test"
PROVIDER_SENTINEL = "recens-integration-provider-sentinel-123456"


class Integration:
    def __init__(self, root: Path, lan: Optional[str], keep: bool) -> None:
        self.root = root
        self.lan = lan
        self.keep = keep
        self.projects = root / "projects"
        self.state = root / "state"
        self.config = root / "config.json"
        self.env = os.environ.copy()
        for key in providers.PROVIDER_ENV_VARS:
            self.env.pop(key, None)
        self.env["OPENROUTER_API_KEY"] = PROVIDER_SENTINEL
        self.env.update(
            {
                "RECENS_CONFIG": str(self.config),
                "RECENS_STATE": str(self.state),
                "RECENS_PROJECTS_ROOT": str(self.projects),
                "RECENS_LAUNCHER_DIR": str(root / "bin"),
                "RECENS_SESSION_ROOT": str(root / "sessions"),
            }
        )
        if lan:
            self.env["RECENS_LAN_ADDRESS"] = lan
        self.env.pop("RECENS_IN_DEVBOX", None)
        self.podman = Podman()
        self.unrelated: Optional[str] = None

    def cli(self, args: List[str], *, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(ROOT / "recens"), *args]
        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if check and proc.returncode != 0:
            raise AssertionError(
                f"command failed ({proc.returncode}): {' '.join(args)}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    def manifest(self) -> Dict[str, Any]:
        return json.loads((self.state / "manifest.json").read_text(encoding="utf-8"))

    def secrets(self) -> Dict[str, Any]:
        return json.loads((self.state / "secrets.json").read_text(encoding="utf-8"))

    def http_json(self, url: str) -> Any:
        code = (
            "import json,urllib.request\n"
            f"print(urllib.request.urlopen({url!r}, timeout=4).read().decode())\n"
        )
        return host_python_json(self.podman, code, timeout=20)

    def assert_health(self, port: int, lan: Optional[str]) -> None:
        ok, detail = host_http_ok(self.podman, f"http://127.0.0.1:{port}/health")
        assert ok, f"loopback health failed: {detail}"
        if lan:
            ok, detail = host_http_ok(self.podman, f"http://{lan}:{port}/health")
            assert ok, f"LAN health failed: {detail}"

    def prepare(self) -> None:
        if self.root.exists():
            if (self.root / MARKER).exists():
                shutil.rmtree(self.root)
            else:
                try:
                    next(self.root.iterdir())
                except StopIteration:
                    pass
                else:
                    raise SystemExit(f"refusing to remove non-test directory: {self.root}")
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / MARKER).write_text("recens integration test\n", encoding="utf-8")
        self.projects.mkdir()
        shutil.copytree(
            ROOT / "examples" / "sampleapp",
            self.projects / "sampleapp",
            ignore=shutil.ignore_patterns("node_modules"),
        )
        config = {
            "schema": 1,
            "projects_root": str(self.projects),
            "lan_address": self.lan,
            "port_range": [19100, 19199],
        }
        self.config.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        if self.lan:
            self.env["RECENS_LAN_ADDRESS"] = self.lan

    def run(self) -> None:
        self.prepare()
        up_proc = self.cli(["up"])
        assert "1. Done -- " in up_proc.stderr and "2. Now  -- " in up_proc.stderr and "3. Next -- " in up_proc.stderr, up_proc.stderr
        assert f"User guide: {USER_GUIDE_URL}" in up_proc.stderr, up_proc.stderr
        assert PROVIDER_SENTINEL not in up_proc.stdout + up_proc.stderr
        manifest = self.manifest()
        lan = manifest["capability"].get("lan_address")
        assert lan, "capability probe did not record a LAN address"
        assert manifest["core"]["containers"].get("devbox"), "devbox not created"
        devbox_id = manifest["core"]["containers"]["devbox"]["id"]
        assert self.podman.container_running(devbox_id), "devbox is not running"
        launcher = self.root / "bin" / "recens"
        assert launcher.is_symlink(), "recens up did not create the launcher symlink"
        assert launcher.resolve() == (ROOT / "recens").resolve()
        item = self.podman.inspect("container", devbox_id) or {}
        assert (item.get("HostConfig") or {}).get("ReadonlyRootfs"), "devbox rootfs is not read-only"
        mounts = item.get("Mounts") or []
        destinations = {str(m.get("Destination")) for m in mounts if isinstance(m, dict)}
        assert "/projects" in destinations, destinations
        assert str(self.projects) in destinations, destinations
        assert "/attachments" in destinations, destinations
        assert "/run/podman/podman.sock" in destinations, destinations
        assert "/home/devbox" not in destinations, destinations
        volumes = manifest["core"].get("volumes", {})
        for key in ("devbox_config", "devbox_chromium", "devbox_data", "devbox_cache", "devbox_state_dir"):
            assert key in volumes, volumes
        outside = self.podman.exec_capture(
            devbox_id, ["sh", "-c", "touch /home/devbox/blocked 2>/dev/null"], check=False
        )
        assert outside.returncode != 0, "devbox wrote outside /projects"
        inside = self.podman.exec_capture(
            devbox_id,
            ["sh", "-c", "touch /projects/.recens-write-check && rm -f /projects/.recens-write-check"],
            check=False,
        )
        assert inside.returncode == 0, inside.stderr.decode("utf-8", "replace")
        rules_check = self.podman.exec_capture(
            devbox_id,
            [
                "python3",
                "-c",
                (
                    "import json; "
                    "c=json.load(open('/home/devbox/.config/opencode/opencode.json')); "
                    "assert 'model' not in c; "
                    "assert 'plugins' not in c; "
                    "assert c.get('default_agent') == 'plan'; "
                    "assert len(c.get('plugin', [])) == 4; "
                    "skills=c.get('skills'); "
                    "paths=skills if isinstance(skills, list) else skills.get('paths', []); "
                    "assert len(paths) >= 4; "
                    "assert c['permission']['edit']['*'] == 'ask'; "
                    "assert c['permission']['bash']['*'] == 'ask'; "
                    "assert '/opt/opencode/harness-rules.md' in c.get('instructions', []); "
                    "open('/opt/opencode/harness-rules.md').read()"
                ),
            ],
            check=False,
        )
        assert rules_check.returncode == 0, (
            "devbox global harness rules or config migration missing: "
            + rules_check.stderr.decode("utf-8", "replace")
        )
        debug_cfg = self.podman.exec_capture(devbox_id, ["opencode", "debug", "config"], check=False)
        assert debug_cfg.returncode == 0, debug_cfg.stderr.decode("utf-8", "replace")
        resolved = json.loads(debug_cfg.stdout.decode("utf-8", "replace"))
        assert len(resolved.get("plugin", [])) >= 4, resolved.get("plugin")
        assert len((resolved.get("skills") or {}).get("paths", [])) >= 4, resolved.get("skills")
        mcp_servers = (resolved.get("mcp") or {})
        fs_entry = mcp_servers.get("filesystem") or (mcp_servers.get("servers") or {}).get("filesystem") or {}
        fs_cmd = fs_entry.get("command", [])
        assert "--read-only" in fs_cmd, fs_cmd
        skill_check = self.podman.exec_capture(devbox_id, ["opencode", "debug", "skill"], check=False)
        assert skill_check.returncode == 0, skill_check.stderr.decode("utf-8", "replace")
        assert b'"name"' in skill_check.stdout, "opencode debug skill returned no skills"
        plan_agent = self.podman.exec_capture(devbox_id, ["opencode", "debug", "agent", "plan"], check=False)
        assert plan_agent.returncode == 0, plan_agent.stderr.decode("utf-8", "replace")
        plan_cfg = json.loads(plan_agent.stdout.decode("utf-8", "replace"))
        edit_rules = [r for r in plan_cfg.get("permission", []) if r.get("permission") == "edit"]
        assert edit_rules and edit_rules[-1].get("action") == "ask", edit_rules[-3:]
        open_outside = self.cli(["open"], check=False)
        assert open_outside.returncode != 0, "open from outside projects root should fail"
        assert "current working directory must be inside the projects root" in open_outside.stderr, open_outside.stderr

        # Unrelated resource that must survive every harness operation.
        self.unrelated = f"recens-it-unrelated-{os.getpid()}"
        self.podman.run(
            [
                "run",
                "-d",
                "--name",
                self.unrelated,
                "--pull=never",
                images.PYTHON,
                "python3",
                "-c",
                "import time; time.sleep(600)",
            ]
        )

        for slug in ("sampleapp", "sampleapp2"):
            project = self.projects / slug
            if slug != "sampleapp":
                shutil.copytree(
                    ROOT / "examples" / "sampleapp",
                    project,
                    ignore=shutil.ignore_patterns("node_modules"),
                )
                descriptor = json.loads((project / "recens.json").read_text())
                descriptor["slug"] = slug
                (project / "recens.json").write_text(json.dumps(descriptor, indent=2) + "\n")
            self.cli(["app", "add", str(project)])
            self.cli(["build", slug])
            self.cli(["test", slug])

        manifest = self.manifest()
        app1 = manifest["apps"]["sampleapp"]
        app2 = manifest["apps"]["sampleapp2"]
        port1, port2 = app1["port"], app2["port"]
        self.assert_health(port1, lan)
        self.assert_health(port2, lan)
        items = self.http_json(f"http://{lan}:{port1}/items")
        assert items["items"] and items["items"][0]["name"] == "seed", items

        # Progress/event log/history and provider-key leak checks.
        history = self.cli(["history", "--limit", "400"])
        assert "step.start" in history.stdout and "cli.finish" in history.stdout, history.stdout
        assert PROVIDER_SENTINEL not in history.stdout
        history_json = self.cli(["history", "--limit", "20", "--json"])
        for line in history_json.stdout.strip().splitlines():
            record = json.loads(line)
            assert PROVIDER_SENTINEL not in json.dumps(record)
        logs_text = "".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in (self.state / "logs").glob("events.jsonl*")
        )
        assert "command" in logs_text and PROVIDER_SENTINEL not in logs_text
        for path in self.state.rglob("*"):
            if path.is_file():
                assert PROVIDER_SENTINEL not in path.read_text(encoding="utf-8", errors="ignore"), str(path)
        for container in [
            *(item["id"] for item in manifest["core"].get("containers", {}).values()),
            *(app["resources"]["testbox"]["id"] for app in (app1, app2)),
            *(app["resources"].get("ingress", {}).get("id", "") for app in (app1, app2)),
        ]:
            if not container:
                continue
            inspected = self.podman.inspect("container", container) or {}
            assert PROVIDER_SENTINEL not in json.dumps(inspected), f"provider key in container {container}"
        image_id = manifest["apps"]["sampleapp"]["iterations"][app1["current_iteration"]]["image_id"]
        inspected_image = self.podman.inspect("image", image_id) or {}
        assert PROVIDER_SENTINEL not in json.dumps(inspected_image), "provider key in built image"

        # A key leaked into the build context is refused without printing the value.
        leak_path = self.projects / "sampleapp" / "leak-test.txt"
        leak_path.write_text(PROVIDER_SENTINEL + "\n", encoding="utf-8")
        try:
            refused = self.cli(["build", "sampleapp"], check=False)
            assert refused.returncode != 0, "build accepted a leaked key in its context"
            assert PROVIDER_SENTINEL not in refused.stdout + refused.stderr
            assert "leak-test.txt" in refused.stderr, refused.stderr
        finally:
            leak_path.unlink()

        # work/open preflight fail clearly when no provider key is present.
        saved_key = self.env.pop("OPENROUTER_API_KEY")
        try:
            no_key = self.cli(["work", "sampleapp"], check=False)
            assert no_key.returncode != 0
            assert "no provider API key" in no_key.stderr, no_key.stderr
            assert PROVIDER_SENTINEL not in no_key.stderr
            open_no_key = self.cli(["open"], check=False)
            assert open_no_key.returncode != 0
            assert "no provider API key" in open_no_key.stderr, open_no_key.stderr
            assert PROVIDER_SENTINEL not in open_no_key.stderr
        finally:
            self.env["OPENROUTER_API_KEY"] = saved_key

        # Testbox isolation: no source/socket, read-only, non-root.
        testbox = self.podman.inspect("container", app1["resources"]["testbox"]["id"]) or {}
        mounts = {str(m.get("Destination")) for m in (testbox.get("Mounts") or []) if isinstance(m, dict)}
        assert "/projects" not in mounts and "/run/podman/podman.sock" not in mounts, mounts
        host_config = testbox.get("HostConfig") or {}
        assert host_config.get("ReadonlyRootfs") is True, "testbox rootfs is writable"
        assert str((testbox.get("Config") or {}).get("User", "")).startswith("1000"), "testbox is not non-root"

        # Network-level negative checks from the app's own internal network.
        devbox_ip = self.podman.container_ip(devbox_id, resource_name(manifest, "devbox-net"))
        app1_net = app1["resources"]["network"]["name"]
        app2_net = app2["resources"]["network"]["name"]
        tb1_ip = self.podman.container_ip(app1["resources"]["testbox"]["id"], app1_net)
        tb2_ip = self.podman.container_ip(app2["resources"]["testbox"]["id"], app2_net)
        pg_id = manifest["core"]["containers"]["postgres"]["id"]
        pg1_ip = self.podman.container_ip(pg_id, app1_net)
        pg2_ip = self.podman.container_ip(pg_id, app2_net)
        targets = {
            "internet": "1.1.1.1:443",
            "host_lan": f"{lan}:{port1}",
            "devbox": f"{devbox_ip}:22",
            "other_testbox": f"{tb2_ip}:3000",
            "other_pg": f"{pg2_ip}:5432",
        }
        gw = host_default_gateway(self.podman)
        if gw:
            targets["gateway"] = f"{gw}:80"
        egress = probe_egress(self.podman, app1_net, targets, timeout=1.5)
        escaped = [name for name, value in egress.items() if value.get("connected")]
        assert not escaped, f"testbox egress escaped: {escaped} ({egress})"
        egress2 = probe_egress(self.podman, app2_net, {"other_testbox": f"{tb1_ip}:3000"}, timeout=1.5)
        assert not egress2["other_testbox"]["connected"], "application networks are not isolated"

        # PostgreSQL is not host-published.
        ports = self.podman.run(["port", pg_id], check=False).stdout.decode().strip()
        assert not ports, f"PostgreSQL has host-published ports: {ports}"

        # Test database works for its test role; development database is not reachable.
        secrets = self.secrets()["apps"]["sampleapp"]
        db = app1["db"]
        ok = self.podman.run_oneshot(
            images.POSTGRES,
            network=app1_net,
            env={"PGPASSWORD": secrets["test_password"]},
            argv=["psql", "-h", str(pg1_ip), "-U", db["test_role"], "-d", db["test_name"], "-Atq", "-c", "select 1"],
        )
        assert ok.returncode == 0, "test role cannot reach its test database"
        denied = self.podman.run_oneshot(
            images.POSTGRES,
            network=app1_net,
            env={"PGPASSWORD": secrets["test_password"]},
            argv=["psql", "-h", str(pg1_ip), "-U", db["test_role"], "-d", db["dev_name"], "-Atq", "-c", "select 1"],
        )
        assert denied.returncode != 0, "test role can reach the development database"
        other = self.podman.run_oneshot(
            images.POSTGRES,
            network=app1_net,
            env={"PGPASSWORD": secrets["test_password"]},
            argv=["psql", "-h", str(pg1_ip), "-U", db["test_role"], "-d", app2["db"]["test_name"], "-Atq", "-c", "select 1"],
        )
        assert other.returncode != 0, "test role can reach another application's database"

        # Failed deployment restores the previous image and the test-data snapshot.
        project = self.projects / "sampleapp"
        backups = {
            name: (project / name).read_bytes()
            for name in ("server.js", "db/migrate.js", "recens.json")
        }
        try:
            migrate = (project / "db/migrate.js").read_text()
            migrate = migrate.replace(
                "'CREATE TABLE IF NOT EXISTS items (id SERIAL PRIMARY KEY, name TEXT NOT NULL)'\n  );",
                "'CREATE TABLE IF NOT EXISTS items (id SERIAL PRIMARY KEY, name TEXT NOT NULL)'\n  );\n  await client.query('DELETE FROM items');",
            )
            (project / "db/migrate.js").write_text(migrate)
            server = (project / "server.js").read_text()
            server = server.replace("await pool.query('SELECT 1');", "throw new Error('forced health failure');")
            (project / "server.js").write_text(server)
            desc = json.loads((project / "recens.json").read_text())
            desc["database"]["schema_revision"] = "2"
            (project / "recens.json").write_text(json.dumps(desc, indent=2) + "\n")
            self.cli(["build", "sampleapp"])
            failed = self.cli(["deploy", "sampleapp"], check=False)
            assert failed.returncode != 0, "forced failing deployment unexpectedly succeeded"
        finally:
            for name, data in backups.items():
                (project / name).write_bytes(data)
        after = self.manifest()["apps"]["sampleapp"]
        assert after["current_iteration"] == app1["current_iteration"], "current iteration changed after failed deploy"
        self.assert_health(port1, lan)
        items = self.http_json(f"http://{lan}:{port1}/items")
        assert items["items"] and items["items"][0]["name"] == "seed", "test data was not restored"

        # Build a few iterations, then prune only old harness-owned images.
        for _ in range(3):
            self.cli(["build", "sampleapp"])
        before = self.manifest()
        old_images = [
            (iteration, record["image_id"])
            for iteration, record in before["apps"]["sampleapp"]["iterations"].items()
            if iteration != before["apps"]["sampleapp"]["current_iteration"]
        ]
        self.cli(["prune", "--yes"])
        after = self.manifest()
        remaining = set(after["apps"]["sampleapp"]["iterations"])
        assert len(remaining) <= 3, f"prune retained too many iterations: {remaining}"
        for iteration, image_id in old_images:
            if iteration not in remaining:
                assert not self.podman.image_id(image_id), "pruned image still exists"
        app2_images = [r["image_id"] for r in after["apps"]["sampleapp2"]["iterations"].values()]
        assert all(self.podman.image_id(i) for i in app2_images), "prune removed another app's image"

        # App removal and scoped installation removal.
        app2_testbox = after["apps"]["sampleapp2"]["resources"]["testbox"]["id"]
        app2_net = after["apps"]["sampleapp2"]["resources"]["network"]["id"]
        self.cli(["app", "remove", "sampleapp2"])
        assert not self.podman.exists("container", app2_testbox), "app testbox not removed"
        assert not self.podman.exists("network", app2_net), "app network not removed"
        # App purge removes snapshots, generated config, and app secrets.
        project3 = self.projects / "sampleapp3"
        shutil.copytree(
            ROOT / "examples" / "sampleapp",
            project3,
            ignore=shutil.ignore_patterns("node_modules"),
        )
        descriptor = json.loads((project3 / "recens.json").read_text())
        descriptor["slug"] = "sampleapp3"
        (project3 / "recens.json").write_text(json.dumps(descriptor, indent=2) + "\n")
        self.cli(["app", "add", str(project3)])
        purge_snapshot = self.state / "snapshots" / "sampleapp3-manual-test.dump"
        purge_snapshot.write_bytes(b"snapshot")
        purge_ingress = self.state / "generated" / "ingress-sampleapp3.conf"
        purge_ingress.write_text("conf\n", encoding="utf-8")
        assert "sampleapp3" in self.secrets()["apps"]
        self.cli(["app", "remove", "sampleapp3", "--purge", "--yes"])
        assert "sampleapp3" not in self.manifest()["apps"]
        assert "sampleapp3" not in self.secrets()["apps"]
        assert not purge_snapshot.exists(), "app purge left snapshot"
        assert not purge_ingress.exists(), "app purge left generated ingress config"

        self.cli(["remove"])
        core = self.manifest()["core"]
        for item in core.get("containers", {}).values():
            assert not self.podman.exists("container", item["id"]), "core container not removed"
        assert self.podman.exists("container", self.unrelated), "unrelated container was removed"
        assert self.podman.exists("volume", resource_name(self.manifest(), "pgdata")), "remove deleted data volume"

        self.cli(["remove", "--purge", "--yes"])
        assert self.podman.exists("container", self.unrelated), "unrelated container was removed by purge"
        assert not (self.state / "manifest.json").exists(), "purge left the manifest"
        assert not (self.state / "logs").exists(), "purge left the event logs"
        assert not (self.state / "snapshots").exists(), "purge left snapshots directory"
        assert not (self.state / "generated").exists(), "purge left generated directory"
        assert not self.state.exists(), "purge left the state directory"
        assert not self.podman.exists("volume", resource_name(before, "pgdata")), "purge left pgdata"
        print("integration checks passed")
        print(json.dumps({"lan": lan, "port": port1, "capability": before["capability"]["mode"]}, indent=2))

    def cleanup(self) -> None:
        if self.unrelated and self.podman.exists("container", self.unrelated):
            self.podman.rm_container(self.unrelated)
        try:
            if (self.state / "manifest.json").exists():
                self.cli(["remove", "--purge", "--yes"], check=False)
        except Exception:  # noqa: BLE001
            pass
        if not self.keep and self.root.exists() and (self.root / MARKER).exists():
            shutil.rmtree(self.root, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="recens-dev real-Podman integration test")
    parser.add_argument("--root", help="host-visible test root directory (default: temporary)")
    parser.add_argument("--lan-address", help="explicit LAN IPv4 address")
    parser.add_argument("--keep", action="store_true", help="keep the test root after the run")
    args = parser.parse_args()
    root = Path(args.root).expanduser() if args.root else Path(
        __import__("tempfile").mkdtemp(prefix="recens-integration-")
    )
    lan = args.lan_address or os.environ.get("RECENS_LAN_ADDRESS")
    test = Integration(root, lan, args.keep)
    try:
        test.run()
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"integration failed: {exc}", file=sys.stderr)
        raise
    finally:
        test.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Offline tests for sync/fleet_sync.py."""
from __future__ import annotations

import datetime as dt
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_sync as fs  # noqa: E402

os.environ["FLEET_DISABLE_GITLEAKS"] = "1"


def good_state(pid="web-app", title="Web app", status="on_track", as_of="2026-12-06T12:00:00Z",
               asks=None, next_items="- Ship v1") -> str:
    asks = asks or {"Open asks": "- None"}
    ask_blocks = "\n\n".join(f"## {h}\n{body}" for h, body in asks.items())
    return (
        f"---\n"
        f"project: {pid}\n"
        f"title: {title}\n"
        f"status: {status}\n"
        f"as_of: {as_of}\n"
        f"updated_by: test\n"
        f"---\n\n"
        f"## Goal\nShip clean software.\n\n"
        f"## Status\n- Build passing.\n\n"
        f"{ask_blocks}\n\n"
        f"## Next\n{next_items}\n\n"
        f"## Key links\n- `{pid}/DECISIONS`\n"
    )


def make_fleet(root: Path, cfg: dict | None = None) -> fs.Fleet:
    cfg = cfg or {
        "name": "test-fleet",
        "cards_dir": "cards",
        "ask_sections": {"me": "Open asks"},
        "projects": {
            "web-app": {"title": "Web app"},
            "private-ops": {"title": "Private ops"},
        },
        "principals": {
            "owner": {"projects": ["web-app", "private-ops"]},
            "guest": {"projects": ["web-app"]},
        },
        "limits": {
            "max_doc_bytes": 200000,
            "max_snapshot_bytes": 3000000,
            "stale_after_minutes": 45,
            "upload_heartbeat_minutes": 20,
        },
    }
    (root / "fleet.json").write_text(json.dumps(cfg), encoding="utf-8")
    return fs.Fleet(root)


class SecretScanTests(unittest.TestCase):
    def test_catches_all_formerly_missed_formats(self):
        # Assemble tokens dynamically so the test file carries no real secret literals.
        samples = [
            ("JSON password", '{"password": "' + "MyReal" + "Password123!" + '"}'),
            ("JSON api_key", '{"api_key": "' + "abc1234567" + "890xyz9876" + '"}'),
            ("JSON secret", '{"secret": "' + "s3cr3tValu3" + "Here99" + '"}'),
            ("YAML token", "token: " + "abcdef123456" + "7890ghij"),
            ("YAML access_code", "access_code: " + "a1b2c3d4e5f6g7h8i9j0k1l2m"),
            ("code label", "guest code: " + "k8m2p9q4r7s1t5v3w6x0y2z8a"),
            ("URL query key", "https://rpc.example.com/?key=" + "AbCdEf123456" + "7890GhIjKlMnOpQrStUv"),
            ("API URL path key", "https://eth-mainnet.example.com/v2/" + "AbCdEf123456" + "7890GhIjKlMnOpQrStUv"),
            ("prefixed seed", "Seed: abandon ability able about above absent absorb abstract absurd abuse access accident"),
            ("two-line seed", "abandon ability able about above absent\nabsorb abstract absurd abuse access accident"),
            ("raw eth key", "0x" + "4c0883a69102937d" * 4),
            ("solana keypair", "[" + ",".join(str((i * 17) % 256) for i in range(32)) + "]"),
            ("dollar password", "password=$" + "ecretPassword123"),
            ("sk-proj key", "sk-" + "proj-AbCdEf1234567890GhIjKlMnOpQrStUvWxYz"),
            ("sendgrid key", "SG." + "abcdefghijklmnopqrstuv" + "." + "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcd"),
            ("PEM header", "-----BEGIN " + "PRIVATE KEY-----"),
        ]
        for name, text in samples:
            with self.subTest(name=name):
                self.assertTrue(fs.scan_secrets(text), f"missed {name}")

    def test_ordinary_lines_and_placeholders_pass(self):
        clean = "\n".join([
            "Status: deployed commit 4c0883a6 on 2026-12-06.",
            "Tx hash: 0x" + "4c0883a69102937d" * 4,
            "password=${DB_PASSWORD}",
            "api_key=<your-key>",
            "token = base64url(hmac(key, msg))",
            "Read https://example.com/docs/getting-started for setup.",
        ])
        self.assertEqual(fs.scan_secrets(clean), [])

    def test_secret_is_never_echoed_into_lint_errors_or_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fleet = make_fleet(root)
            secret_val = "sk-" + "proj-AbCdEf1234567890GhIjKlMnOpQrStUvWx"
            heading_secret = "secret=" + "MyLeakedSecret12345"
            card = good_state(status=secret_val) + f"\n## {heading_secret}\n"
            p = root / "cards" / "web-app" / "STATE.md"
            p.parent.mkdir(parents=True)
            p.write_text(card, encoding="utf-8")
            snap = fs.build_snapshot(fleet, use_gitleaks=False)
            raw = json.dumps(snap)
            self.assertNotIn(secret_val, raw)
            self.assertNotIn("MyLeakedSecret12345", raw)
            proj = snap["projects"][0]
            self.assertFalse(proj["card_valid"])
            self.assertTrue(any("secret:" in e for e in proj["lint_errors"]))
            self.assertEqual([d for d in snap["docs"] if d["id"] == "web-app/STATE"], [])


class LintAndParityTests(unittest.TestCase):
    def test_numbered_lists_and_fences_match_server_rules(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fleet = make_fleet(root)
            card = good_state(next_items="1. First step\n2. Second step\n   ~~~~\n   ~~~\n## Fake\n   ~~~~")
            p = root / "cards" / "web-app" / "STATE.md"
            p.parent.mkdir(parents=True)
            p.write_text(card, encoding="utf-8")
            pl = fs.lint_project(fleet, "web-app", now=fs.parse_time("2026-12-06T12:00:00Z"))
            self.assertTrue(pl.card_valid, [str(f) for f in pl.findings])

    def test_tab_indented_fence_is_not_treated_as_code_fence(self):
        lines = ["\t```", "## Goal", "\t```"]
        visible = [line for _i, line in fs._markdown_lines(lines)]
        self.assertIn("## Goal", visible)

    def test_cross_project_leak_flagged_on_shared_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fleet = make_fleet(root)
            card = good_state(next_items="- Rotate keys from `private-ops/STATE`.")
            p = root / "cards" / "web-app" / "STATE.md"
            p.parent.mkdir(parents=True)
            p.write_text(card, encoding="utf-8")
            pl = fs.lint_project(fleet, "web-app", now=fs.parse_time("2026-12-06T12:00:00Z"))
            self.assertTrue(any("cross-project leak" in f.message for f in pl.findings))


class GitAndInitTests(unittest.TestCase):
    def test_read_only_git_summary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "demo-repo"
            repo.mkdir()
            env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "Test",
                   "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "Test",
                   "GIT_COMMITTER_EMAIL": "t@example.com"}
            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=env)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "Initial commit"], check=True, env=env)
            (repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")
            info = fs.read_git_summary(repo)
            self.assertIsNotNone(info)
            self.assertEqual(info["branch"], "main")
            self.assertEqual(info["last_commit_subject"], "Initial commit")
            self.assertEqual(info["dirty_count"], 1)

    def test_init_scaffolds_clean_project_and_lints_clean(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = fs.main(["--root", str(root), "init", "--project", "alpha", "--project", "beta"])
            self.assertEqual(rc, 0)
            self.assertTrue((root / "fleet.json").is_file())
            self.assertTrue((root / "cards" / "alpha" / "STATE.md").is_file())
            self.assertTrue((root / "secrets" / "sync.env").is_file())
            self.assertTrue((root / "secrets" / "access-codes.json").is_file())
            self.assertEqual((root / "secrets" / "sync.env").stat().st_mode & 0o777, 0o600)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_lint = fs.main(["--root", str(root), "--no-gitleaks", "lint"])
            self.assertEqual(rc_lint, 0)


class UploadAndRevokeTests(unittest.TestCase):
    def test_upload_skips_unchanged_and_revoke_posts(self):
        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_PUT(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                received.append(("PUT", self.path, self.headers.get("Authorization"), json.loads(body)))
                resp = json.dumps({"ok": True, "generated_at": "2026-12-06T12:00:00Z", "docs": 1}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                received.append(("POST", self.path, self.headers.get("Authorization"), json.loads(body)))
                resp = json.dumps({"ok": True, "deleted": 2, "revoked_before": "2026-12-06T12:00:00Z"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)

            def log_message(self, *_args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                fleet = make_fleet(root)
                p = root / "cards" / "web-app" / "STATE.md"
                p.parent.mkdir(parents=True)
                p.write_text(good_state(), encoding="utf-8")
                snap = fs.build_snapshot(fleet, use_gitleaks=False)
                snap_file = fleet.state_dir / "snapshot.json"
                fs.write_private(snap_file, fs.encode_snapshot(snap))
                token = "sync-test-token-123456"
                fs.write_private(
                    root / "secrets" / "sync.env",
                    f"FLEET_SERVER_URL=http://127.0.0.1:{port}\nFLEET_SYNC_TOKEN={token}\n".encode(),
                )
                outcome1, _msg1 = fs.upload(fleet, snap_file)
                self.assertEqual(outcome1, "ok")
                outcome2, msg2 = fs.upload(fleet, snap_file)
                self.assertEqual(outcome2, "skipped")
                self.assertIn("unchanged", msg2)
                outcome3, msg3 = fs.revoke_principal(fleet, "guest")
                self.assertEqual(outcome3, "ok")
                self.assertIn("revoked guest", msg3)
                self.assertEqual([r[:2] for r in received], [
                    ("PUT", "/admin/config"),
                    ("PUT", "/admin/snapshot"),
                    ("POST", "/admin/revoke"),
                ])
                self.assertEqual(received[2][3], {"principal": "guest"})
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

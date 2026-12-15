import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent / ".agents" / "skills" / "diffusion-interface"
sys.path.insert(0, str(SKILL_DIR))

from diffusion_interface import workspace as ws  # noqa: E402
from diffusion_interface.server import (  # noqa: E402
    DiffusionEngine, StateStore, build_prompt, create_server, extract_inline_comments, request_authorized,
)


class TestDiffusionInterface(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp_dir.name) / "state.json"
        self.store = StateStore(self.state_path)
        self.engine = DiffusionEngine(self.store)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_initial_blank_canvas_and_version_tree(self) -> None:
        snap = self.store.get_snapshot()
        self.assertEqual(snap["root_id"], "v0-root")
        self.assertEqual(snap["active_node_id"], "v0-root")
        root = snap["nodes"]["v0-root"]
        self.assertEqual(root["version_num"], 0)
        self.assertEqual(root["content"], "")
        self.assertEqual(root["seed_outline"], "")

    def test_seed_to_polished_generation_and_comment_regeneration_tree(self) -> None:
        # 1. User enters seed outline on v0 and clicks Generate
        job1 = self.store.create_generation_job({
            "parent_id": "v0-root",
            "seed_outline": "# Distributed Cache Engine\n- Low latency edge replication\n- Automatic invalidation policies",
            "content": "",
            "params": {"provider": "local_synth"},
        })
        self.engine._run_job(job1["id"])

        snap1 = self.store.get_snapshot()
        v1_id = snap1["active_node_id"]
        self.assertNotEqual(v1_id, "v0-root")
        v1 = snap1["nodes"][v1_id]
        self.assertEqual(v1["parent_id"], "v0-root")
        self.assertEqual(v1["version_num"], 1)
        self.assertIn("Distributed Cache Engine", v1["content"])
        self.assertEqual(v1["provider_used"], "Offline stub (no LLM)")

        # 2. User adds an inline comment across the generated content and regenerates -> v2
        c1 = self.store.add_comment(v1_id, {
            "quote": "Low latency edge replication",
            "comment": "Expand with sub-5ms p99 SLA metrics",
        })
        self.assertFalse(c1["resolved"])

        job2 = self.store.create_generation_job({
            "parent_id": v1_id,
            "seed_outline": v1["seed_outline"],
            "content": v1["content"],
            "comments": self.store.get_snapshot()["nodes"][v1_id]["comments"],
            "params": {**v1["params"], "provider": "local_synth"},
        })
        self.engine._run_job(job2["id"])

        snap2 = self.store.get_snapshot()
        v2_id = snap2["active_node_id"]
        v2 = snap2["nodes"][v2_id]
        self.assertEqual(v2["parent_id"], v1_id)
        self.assertEqual(v2["version_num"], 2)
        self.assertIn("sub-5ms p99 SLA metrics", v2["content"])
        self.assertTrue(all(c["resolved"] for c in v2["comments"]))

        # 3. User types an inline comment directly in the notepad (e.g. // comment) and taps Diffuse -> v3
        job3 = self.store.create_generation_job({
            "parent_id": v2_id,
            "content": v2["content"] + "\n// Add a short rollout checklist at the end",
            "seed_outline": v2["content"] + "\n// Add a short rollout checklist at the end",
            "params": {**v2["params"], "provider": "local_synth"},
        })
        self.engine._run_job(job3["id"])
        snap3 = self.store.get_snapshot()
        v3_id = snap3["active_node_id"]
        v3 = snap3["nodes"][v3_id]
        self.assertEqual(v3["parent_id"], v2_id)
        self.assertEqual(v3["version_num"], 3)
        self.assertNotIn("// Add a short rollout checklist", v3["content"])

        # 4. User switches back to v1 and forks a branch -> v4 (branching DAG)
        v4 = self.store.create_Manual_Fork(v1_id, {
            "content": v1["content"] + "\n\n## Custom User Section\nHand-edited branch.",
            "diff_summary": "Manual branch from v1",
        })
        self.assertEqual(v4["parent_id"], v1_id)
        self.assertEqual(v4["version_num"], 4)
        # 5. User clicks 'New' -> creates a brand-new diffusion folder without destroying previous work
        first_doc_id = self.store.doc_id
        first_folder = Path(self.store.doc_dir)
        self.assertTrue((first_folder / "tree.json").exists())
        self.assertTrue((first_folder / "v1.html").exists())
        self.assertTrue((first_folder / "latest.html").exists())

        snap_new = self.store.reset_workspace()
        second_doc_id = self.store.doc_id
        self.assertNotEqual(first_doc_id, second_doc_id)
        self.assertEqual(snap_new["active_node_id"], "v0-root")
        self.assertEqual(len(snap_new["nodes"]), 1)
        self.assertEqual(len(snap_new["documents"]), 2)

        # Switching back to the first diffusion folder restores all 5 versions intact
        snap_restored = self.store.load_document(first_doc_id)
        self.assertEqual(snap_restored["doc_id"], first_doc_id)
        self.assertEqual(len(snap_restored["nodes"]), 5)

    def test_html_inline_comments_are_extracted_into_job(self) -> None:
        html = (
            "<h1>Ice House</h1><div>// Enhance with some public domain pics</div>"
            "<p>Built in 1842.<br>&gt;&gt; cite a source<br>Still standing.</p>"
            "<pre><code>// keep this code comment</code></pre>"
        )
        comments, cleaned = extract_inline_comments(html)
        self.assertEqual([c["comment"] for c in comments], ["Enhance with some public domain pics", "cite a source"])
        self.assertEqual(comments[0]["quote"], "Ice House")
        self.assertEqual(comments[1]["quote"], "Built in 1842.")
        self.assertNotIn("Enhance with", cleaned)
        self.assertNotIn("cite a source", cleaned)
        self.assertIn("// keep this code comment", cleaned)
        self.assertIn("Still standing.", cleaned)
        self.assertNotIn("<div></div>", cleaned)

        job = self.store.create_generation_job({"parent_id": "v0-root", "content": html})
        self.assertEqual(len(job["comments"]), 2)
        self.assertEqual(job["working_content"], cleaned)
        # Inline comments live on the job only, never on the parent node's comment list.
        self.assertEqual(self.store.get_snapshot()["nodes"]["v0-root"]["comments"], [])

    def test_edits_to_generated_versions_become_drafts(self) -> None:
        job = self.store.create_generation_job({"parent_id": "v0-root", "content": "seed"})
        v1 = self.store.complete_job(job["id"], "<h1>Original</h1>")
        self.store.update_node(v1["id"], {"content": "<h1>Original</h1><div>// more</div>"})
        node = self.store.get_snapshot()["nodes"][v1["id"]]
        self.assertEqual(node["content"], "<h1>Original</h1>")
        self.assertEqual(node["draft"], "<h1>Original</h1><div>// more</div>")
        # Typing back to the original clears the draft
        self.store.update_node(v1["id"], {"content": "<h1>Original</h1>"})
        self.assertNotIn("draft", self.store.get_snapshot()["nodes"][v1["id"]])
        # Diffusing from a draft consumes it and records it as the child's input
        self.store.update_node(v1["id"], {"content": "<h1>Edited</h1>"})
        job2 = self.store.create_generation_job({"parent_id": v1["id"], "content": "<h1>Edited</h1>"})
        v2 = self.store.complete_job(job2["id"], "<h1>Better</h1>")
        snap = self.store.get_snapshot()
        self.assertNotIn("draft", snap["nodes"][v1["id"]])
        self.assertEqual(v2["input_content"], "<h1>Edited</h1>")
        # Saving a draft as its own version
        self.store.update_node(v2["id"], {"content": "<h1>Hand tuned</h1>"})
        v3 = self.store.create_Manual_Fork(v2["id"], {"content": "<h1>Hand tuned</h1>", "from_draft": True})
        snap = self.store.get_snapshot()
        self.assertNotIn("draft", snap["nodes"][v2["id"]])
        self.assertEqual(snap["nodes"][v3["id"]]["content"], "<h1>Hand tuned</h1>")

    def test_cancel_blocks_late_results_and_allows_new_jobs(self) -> None:
        job = self.store.create_generation_job({"parent_id": "v0-root", "content": "seed"})
        with self.assertRaises(ValueError):
            self.store.create_generation_job({"parent_id": "v0-root", "content": "again"})
        self.assertEqual(self.store.cancel_job(job["id"]), [job["id"]])
        self.store.update_job_step(job["id"], 2, "late step", "x")
        self.assertEqual(self.store.get_job(job["id"])["status"], "cancelled")
        with self.assertRaises(ValueError):
            self.store.complete_job(job["id"], "<p>late</p>")
        self.assertEqual(len(self.store.get_snapshot()["nodes"]), 1)
        self.store.create_generation_job({"parent_id": "v0-root", "content": "again"})

    def test_interrupted_jobs_are_recovered_on_restart(self) -> None:
        job = self.store.create_generation_job({"parent_id": "v0-root", "content": "seed"})
        restarted = StateStore(self.state_path)
        recovered = restarted.get_job(job["id"])
        self.assertEqual(recovered["status"], "error")
        self.assertIn("Interrupted", recovered["error"])

    def test_live_listener_does_not_redeliver_claimed_jobs(self) -> None:
        job = self.store.create_generation_job({"parent_id": "v0-root", "content": "seed"})
        first = self.store.wait_for_pending_job(timeout=0.1)
        self.assertEqual([j["id"] for j in first], [job["id"]])
        self.assertEqual(self.store.wait_for_pending_job(timeout=0.1), [])
        # The engine's "awaiting live session" step must not un-claim it.
        self.store.update_job_step(job["id"], 1, "waiting", "", status="pending", provider_used="awaiting_live_session")
        self.assertEqual(self.store.get_job(job["id"])["provider_used"], "claimed_by_live_session")
        self.assertEqual(self.store.wait_for_pending_job(timeout=0.1), [])
        self.store.register_agent_heartbeat("Claude Code", mode="agent_bridge")
        self.assertTrue(self.store.agent_summary()["live_session"])

    def test_long_poll_and_blank_doc_filtering(self) -> None:
        v = self.store.state_version
        self.assertFalse(self.store.wait_for_change(v, 0.05))
        self.store.update_node("v0-root", {"content": "<p>hello</p>"})
        self.assertTrue(self.store.wait_for_change(v, 0.05))
        self.store.reset_workspace()
        self.store.reset_workspace()  # leaves an untouched blank doc behind
        docs = self.store.get_snapshot()["documents"]
        self.assertEqual(len(docs), 2)  # the "hello" doc + the current blank one
        self.assertTrue(any(d["is_current"] for d in docs))


class TestNativeFormats(unittest.TestCase):
    """Emacs documents are Org or Markdown end to end: no HTML, no conversion."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(Path(tmp.name) / "state.json")
        self.engine = DiffusionEngine(self.store)

    def test_org_document_round_trip(self) -> None:
        snap = self.store.reset_workspace("org")
        self.assertEqual(snap["format"], "org")
        page = "* Tea\nrough notes\n// make it about green tea\n#+begin_src python\n// keep me\n#+end_src\n>> add temps"
        self.store.update_node("v0-root", {"content": page, "seed_outline": page})
        job = self.store.create_generation_job({"parent_id": "v0-root"})
        self.assertEqual(job["format"], "org")
        self.assertEqual([c["comment"] for c in job["comments"]], ["make it about green tea", "add temps"])
        self.assertEqual(job["comments"][1]["quote"], "// keep me")  # the code line, not #+end_src
        self.assertIn("// keep me", job["working_content"])
        self.assertNotIn("green tea", job["working_content"])

        node = self.store.complete_job(job["id"], "* Green tea\nBrew at 80°C.")
        folder = Path(self.store.get_snapshot()["folder_path"])
        self.assertEqual((folder / f"v{node['version_num']}.org").read_text(), "* Green tea\nBrew at 80°C.")
        self.assertEqual((folder / "latest.org").read_text(), "* Green tea\nBrew at 80°C.")
        self.assertFalse(list(folder.glob("*.html")))
        doc = next(d for d in self.store.get_snapshot()["documents"] if d["is_current"])
        self.assertEqual(doc["format"], "org")

    def test_markdown_is_never_sniffed_as_html(self) -> None:
        self.store.reset_workspace("markdown")
        page = "# Links\nsee <https://example.com>\n// shorter\n```\n// code\n```\n>> a nested quote"
        self.store.update_node("v0-root", {"content": page})
        job = self.store.create_generation_job({"parent_id": "v0-root"})
        self.assertEqual([c["comment"] for c in job["comments"]], ["shorter"])
        self.assertIn(">> a nested quote", job["working_content"])
        self.assertIn("// code", job["working_content"])

    def test_headless_fallback_writes_the_document_format(self) -> None:
        self.store.reset_workspace("org")
        self.store.update_node("v0-root", {"content": "* Notes\n// tighten"})
        job = self.store.create_generation_job({"parent_id": "v0-root", "params": {"provider": "local_synth"}})
        self.assertIn("Output only an Org document", build_prompt(job, job["comments"]))
        self.engine._run_job(job["id"])
        content = self.store.get_snapshot()["nodes"][self.store.get_snapshot()["active_node_id"]]["content"]
        self.assertIn("* Requested changes\n- tighten", content)
        self.assertNotIn("<", content)

    def test_existing_documents_are_html_and_unknown_formats_are_refused(self) -> None:
        self.assertEqual(self.store.get_snapshot()["format"], "html")
        with self.assertRaises(ValueError):
            self.store.reset_workspace("docx")


def _lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") or ip == "0.0.0.0" else ip
    except OSError:
        return None


class TestLanAccess(unittest.TestCase):
    """With --lan, only this machine and holders of the access token get in."""

    def test_authorization_rule(self) -> None:
        tok = "s3cret-token"
        self.assertTrue(request_authorized(None, "192.168.1.9", {}, "/api/state", ""))
        for local in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            self.assertTrue(request_authorized(tok, local, {}, "/api/generate", ""))
        remote = "192.168.1.9"
        self.assertFalse(request_authorized(tok, remote, {}, "/api/generate", ""))
        self.assertFalse(request_authorized(tok, remote, {"X-Diffusion-Interface-Token": "wrong"}, "/api/state", ""))
        self.assertTrue(request_authorized(tok, remote, {"X-Diffusion-Interface-Token": tok}, "/api/state", ""))
        self.assertTrue(request_authorized(tok, remote, {"Cookie": f"a=b; di_token={tok}"}, "/api/comment/add", ""))
        self.assertTrue(request_authorized(tok, remote, {}, "/", f"token={tok}"))
        self.assertFalse(request_authorized(tok, remote, {}, "/api/state", f"token={tok}"))  # link only opens the page

    @unittest.skipUnless(_lan_ip(), "no LAN address")
    def test_other_devices_need_the_token(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        httpd = create_server(host="0.0.0.0", port=0, state_path=Path(tmp.name) / "state.json", token="tok123")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://{_lan_ip()}:{httpd.server_address[1]}"

        def status(path, headers=None, data=None):
            req = urllib.request.Request(base + path, headers=headers or {}, data=data)
            opener = urllib.request.build_opener(type("NoRedirect", (urllib.request.HTTPRedirectHandler,), {
                "redirect_request": lambda *a, **k: None}))
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, resp.headers
            except urllib.error.HTTPError as e:
                e.close()
                return e.code, e.headers

        self.assertEqual(status("/")[0], 401)
        self.assertEqual(status("/api/state")[0], 401)
        self.assertEqual(status("/api/generate", {"Content-Type": "application/json"}, b"{}")[0], 401)
        code, headers = status("/?token=tok123")
        self.assertEqual(code, 302)
        self.assertIn("di_token=tok123", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertEqual(status("/api/state", {"Cookie": "di_token=tok123"})[0], 200)
        # This machine needs no token.
        with urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/api/state", timeout=5) as resp:
            self.assertEqual(resp.status, 200)


class TestWorkspaces(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def repo(self, name: str) -> Path:
        path = self.root / name
        (path / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        return path

    def run_script(self, script: str, *args: str, cwd: Path) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("DIFFUSION_INTERFACE_")}
        return subprocess.run([sys.executable, str(SKILL_DIR / "scripts" / script), *args],
                              cwd=cwd, env=env, capture_output=True, text=True, timeout=40)

    def start(self, cwd: Path, root: Path, *args: str) -> dict:
        res = self.run_script("start_server.py", "--no-browser", *args, cwd=cwd)
        self.assertEqual(res.returncode, 0, res.stderr)
        info = ws.read_server_info(root)
        self.addCleanup(self.stop, info["pid"])
        return info

    @staticmethod
    def stop(pid: int) -> None:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            return
        time.sleep(0.3)

    def test_documents_live_in_state_dir(self) -> None:
        store = StateStore(self.root / ".diffusion-interface" / "state.json")
        self.assertEqual(store.documents_dir, self.root / ".diffusion-interface" / "diffusions")
        self.assertEqual(store.workspace, self.root)

    def test_probe_rejects_other_servers(self) -> None:
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

        class Quiet(SimpleHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

        for server, expected in ((ThreadingHTTPServer(("127.0.0.1", 0), Quiet), False),
                                 (create_server(port=0, workspace=self.root), True)):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.assertEqual(ws.probe(f"http://127.0.0.1:{server.server_address[1]}") is not None, expected)

    def test_other_websites_cannot_use_the_api(self) -> None:
        import http.client

        server = create_server(port=0, workspace=self.root)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        own = f"127.0.0.1:{port}"
        js, bridge = {"Content-Type": "application/json"}, {ws.BRIDGE_HEADER: "1"}

        def call(method: str, path: str, headers: dict) -> int:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(method, path, body="{}" if method == "POST" else None, headers={"Host": own, **headers})
            res = conn.getresponse()
            self.assertIsNone(res.getheader("Access-Control-Allow-Origin"))
            res.read()
            conn.close()
            return res.status

        wait, new = "/api/agent/wait?timeout=0", "/api/doc/new"
        for method, path, headers, expected in (
            # the UI and the bridge
            ("GET", "/", {"Sec-Fetch-Site": "cross-site"}, 200),  # following a link to the page
            ("GET", "/api/state", {"Sec-Fetch-Site": "same-origin"}, 200),
            ("GET", "/api/state", {"Host": f"localhost:{port}"}, 200),
            ("GET", "/api/state", {"Host": f"192.168.1.5:{port}"}, 200),  # phone, with --lan
            ("GET", "/api/state", {"Host": f"[::1]:{port}"}, 200),
            ("POST", new, {**js, "Origin": f"http://{own}"}, 200),
            ("POST", new, {"Content-Type": "application/json; charset=utf-8"}, 200),
            ("GET", wait, bridge, 200),
            # other websites
            ("GET", "/api/state", {"Origin": "https://evil.example"}, 403),
            ("GET", "/api/state", {"Origin": "http://127.0.0.1:1"}, 403),
            ("GET", "/api/state", {"Origin": "null"}, 403),
            ("GET", "/api/state", {"Sec-Fetch-Site": "cross-site"}, 403),
            ("GET", "/api/state", {"Sec-Fetch-Site": "same-site"}, 403),
            ("GET", "/api/state", {"Host": f"evil.example:{port}"}, 403),
            ("GET", "/", {"Host": "evil.example"}, 403),
            ("GET", "/api/state", {"Host": ""}, 403),
            ("GET", wait, {}, 403),
            ("POST", new, {**js, "Origin": "https://evil.example"}, 403),
            ("POST", new, {"Content-Type": "text/plain"}, 415),
            ("POST", new, {}, 415),
            ("OPTIONS", new, {"Origin": "https://evil.example"}, 501),
        ):
            with self.subTest(method=method, path=path, headers=headers):
                self.assertEqual(call(method, path, headers), expected)

    def test_two_repos_run_side_by_side(self) -> None:
        a, b = self.repo("a"), self.repo("b")
        (a / "diffusion_interface").mkdir()  # must not shadow the skill's own package
        (a / "diffusion_interface" / "__init__.py").write_text("raise RuntimeError('shadowed')")
        (a / "json.py").write_text("raise RuntimeError('shadowed')")
        info_a, info_b = self.start(a / "sub", a), self.start(b, b)
        self.assertNotEqual(info_a["port"], info_b["port"])
        self.assertEqual(info_a["host"], "127.0.0.1")
        self.assertIn("Reusing", self.run_script("start_server.py", "--no-browser", cwd=a).stdout)
        self.assertEqual(ws.read_server_info(a), info_a)

        self.assertEqual(self.run_script("agent_bridge.py", "push", "--content", "<p>only in a</p>", cwd=a / "sub").returncode, 0)
        self.assertIn("only in a", self.run_script("agent_bridge.py", "status", cwd=a).stdout)
        self.assertNotIn("only in a", self.run_script("agent_bridge.py", "status", cwd=b).stdout)
        self.assertTrue((a / ".diffusion-interface" / "diffusions").is_dir())

        def git_status() -> str:
            return subprocess.run(["git", "-C", str(b), "status", "--porcelain"], capture_output=True, text=True).stdout

        self.assertEqual(git_status(), "?? .diffusion-interface/\n")  # git is left alone by default
        self.run_script("start_server.py", "--no-browser", "--git-exclude", cwd=b)
        self.assertEqual(git_status(), "")

        self.stop(info_b["pid"])
        self.assertEqual(self.start(b, b)["port"], info_b["port"])  # port is sticky

    def test_restart_replaces_the_server_on_the_same_port(self) -> None:
        a = self.repo("a")
        first = self.start(a, a)
        url = f"http://127.0.0.1:{first['port']}"
        doc_before = json.loads(urllib.request.urlopen(f"{url}/api/state").read())["doc_id"]

        second = self.start(a, a, "--restart")
        self.assertNotEqual(second["pid"], first["pid"])
        self.assertEqual(second["port"], first["port"])
        with self.assertRaises(ProcessLookupError):
            os.kill(first["pid"], 0)
        self.assertEqual(ws.probe(url)["pid"], second["pid"])
        self.assertEqual(json.loads(urllib.request.urlopen(f"{url}/api/state").read())["doc_id"], doc_before)

    def test_restart_without_a_running_server_just_starts_one(self) -> None:
        a = self.repo("a")
        info = self.start(a, a, "--restart")
        self.assertEqual(ws.probe(f"http://127.0.0.1:{info['port']}")["pid"], info["pid"])

    def test_second_server_for_a_workspace_is_refused(self) -> None:
        a = self.repo("a")
        self.start(a, a)
        res = self.run_script("start_server.py", "--serve", "--workspace", str(a), cwd=a)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("already running", res.stderr)

    def test_lan_start_prints_a_private_link_and_stop_stops_it(self) -> None:
        a = self.repo("a")
        res = self.run_script("start_server.py", "--no-browser", "--lan", cwd=a)
        self.assertEqual(res.returncode, 0, res.stderr)
        info = ws.read_server_info(a)
        self.addCleanup(self.stop, info["pid"])
        self.assertTrue(info.get("token"))
        self.assertIn(f"/?token={info['token']}", res.stdout)
        self.assertEqual(ws.server_file(a).stat().st_mode & 0o777, 0o600)
        self.assertIn("--stop", res.stdout)
        res = self.run_script("start_server.py", "--stop", cwd=a)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Stopped server", res.stdout)
        self.assertIsNone(ws.find_server(a))
        self.assertIn("No server running", self.run_script("start_server.py", "--stop", cwd=a).stdout)

    def test_local_server_has_no_token(self) -> None:
        a = self.repo("a")
        self.start(a, a)
        self.assertNotIn("token", ws.read_server_info(a))

    def test_occupied_port_fails_and_bridge_reports_missing_server(self) -> None:
        a = self.repo("a")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            res = self.run_script("start_server.py", "--no-browser", "--port", str(s.getsockname()[1]), cwd=a)
        self.assertEqual(res.returncode, 1)
        self.assertIn("already in use", res.stderr)
        res = self.run_script("agent_bridge.py", "listen", cwd=a)
        self.assertEqual(res.returncode, 1)
        self.assertIn("No Diffusion Interface server running", res.stderr)

    def test_ui_emacs_opens_the_page_in_emacs(self) -> None:
        a = self.repo("a")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        args_file = self.root / "emacs-args.txt"
        # No Emacs server (so the user's real one is never touched), then a new Emacs that stays up.
        (bin_dir / "emacsclient").write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / "emacs").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{args_file}'\nsleep 5\n")
        for f in bin_dir.iterdir():
            f.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith("DIFFUSION_INTERFACE_")}
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        res = subprocess.run([sys.executable, str(SKILL_DIR / "scripts" / "start_server.py"),
                              "--ui", "emacs", "--emacs-format", "markdown"],
                             cwd=a, env=env, capture_output=True, text=True, timeout=40)
        info = ws.read_server_info(a)
        self.addCleanup(self.stop, info["pid"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Opened in a new Emacs", res.stdout)
        expr = args_file.read_text().splitlines()[1]
        self.assertIn(str(SKILL_DIR / "emacs" / "diffusion"), expr)
        self.assertIn("(setq diffusion-format (quote markdown))", expr)
        self.assertIn(f':{info["port"]}")', expr)

    def _start_with_fake_tools(self, cwd: Path, tools: dict, extra_env: dict, *args: str):
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        for name, body in tools.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("DIFFUSION_INTERFACE_") and k not in ("TMUX", "TMUX_PANE")}
        env.update(extra_env)
        env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
        res = subprocess.run([sys.executable, str(SKILL_DIR / "scripts" / "start_server.py"), *args],
                             cwd=cwd, env=env, capture_output=True, text=True, timeout=40)
        info = ws.read_server_info(cwd)
        self.addCleanup(self.stop, info["pid"])
        return res, info

    def test_emacs_terminal_splits_the_tmux_pane(self) -> None:
        a = self.repo("a")
        args_file = self.root / "tmux-args.txt"
        res, info = self._start_with_fake_tools(
            a, {"emacs": "exit 0", "tmux": f"printf '%s\\n' \"$@\" > '{args_file}'"},
            {"TMUX": "/tmp/fake-tmux,1,0", "TMUX_PANE": "%7"}, "--ui", "emacs", "--emacs-terminal")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("new tmux pane above", res.stdout)
        tmux_args = args_file.read_text().splitlines()
        self.assertEqual(tmux_args[:5], ["split-window", "-v", "-b", "-t", "%7"])
        self.assertIn(" -nw --eval ", tmux_args[-1])
        self.assertIn("(quote org)", tmux_args[-1])
        self.assertIn(f':{info["port"]}', tmux_args[-1])

    def test_emacs_terminal_outside_tmux_prints_the_command(self) -> None:
        a = self.repo("a")
        res, _ = self._start_with_fake_tools(a, {"emacs": "exit 0", "tmux": "exit 1"}, {},
                                             "--ui", "emacs", "--emacs-terminal")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Not running inside tmux", res.stderr)
        self.assertIn(" -nw --eval ", res.stderr)

    @unittest.skipUnless(shutil.which("emacs"), "Emacs not installed")
    def test_emacs_package_byte_compiles_cleanly(self) -> None:
        src = self.root / "diffusion.el"
        src.write_text((SKILL_DIR / "emacs" / "diffusion.el").read_text())
        res = subprocess.run(["emacs", "-Q", "--batch", "-L", str(self.root), "-f", "batch-byte-compile", str(src)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("Warning", res.stderr)


if __name__ == "__main__":
    unittest.main()

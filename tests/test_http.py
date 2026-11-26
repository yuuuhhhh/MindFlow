"""Loopback transport tests on an ephemeral port with an isolated media root."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tornado.httpclient import HTTPClientError, HTTPRequest
from tornado.testing import AsyncHTTPTestCase, gen_test
from tornado.websocket import websocket_connect

from app import main
from app.controller import Controller, ExperimentError
from experiment_fixture import make_experiment_root


class FakeController:
    def __init__(self, root):
        self.root = root
        self.clients = set()
        self.catalog = [{"video_id": "V01", "path": "materials/V01/video.mp4",
                         "url": "/media/materials/V01/video.mp4"}]
        self.actions = []

    def state(self):
        return {"mode": "simulation", "session": None, "quality": {"data_status": "waiting"}}

    def clock(self):
        return 123456789

    def utc(self):
        return "2026-11-15T12:00:00+00:00"

    def waveform(self, after_sequence=0):
        return None

    async def action(self, name, body):
        self.actions.append((name, body))
        if name not in ("heartbeat", "preflight"):
            raise ExperimentError("无效测试操作")
        return {"accepted": name}


class HttpTests(AsyncHTTPTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mema-http-test-")
        self.root = Path(self.temporary.name)
        (self.root / "web").mkdir()
        (self.root / "web" / "index.html").write_text("<html>中文模拟测试</html>", encoding="utf-8")
        (self.root / "materials/V01").mkdir(parents=True)
        self.media_bytes = bytes(range(64))
        (self.root / "materials/V01/video.mp4").write_bytes(self.media_bytes)
        (self.root / "materials/V01/unlisted.mp4").write_bytes(b"unlisted-media")
        (self.root / "attention_video").mkdir()
        (self.root / "attention_video" / "01.mp4").write_bytes(b"retired-attention")
        (self.root / "relax_video").mkdir()
        (self.root / "relax_video" / "01.mp4").write_bytes(b"retired-relax")
        (self.root / "private.txt").write_bytes(b"never-serve-this")
        self.controller = FakeController(self.root)
        self.root_patch = patch.object(main, "ROOT", self.root)
        self.root_patch.start()
        super().setUp()

    def tearDown(self):
        try:
            super().tearDown()
        finally:
            self.root_patch.stop()
            self.temporary.cleanup()

    def get_app(self):
        return main.make_app(self.controller)

    def test_local_page_state_and_clock_routes(self):
        page = self.fetch("/")
        self.assertEqual(page.code, 200)
        self.assertIn("中文模拟测试", page.body.decode())
        self.assertEqual(page.headers.get("Cache-Control"), "no-cache")
        state = self.fetch("/api/state")
        self.assertEqual(state.code, 200)
        self.assertEqual(json.loads(state.body), self.controller.state())
        self.assertEqual(state.headers["Cache-Control"], "no-store")
        clock = self.fetch("/api/clock")
        self.assertEqual(json.loads(clock.body)["server_monotonic_ns"], 123456789)

    def test_api_accepts_object_and_rejects_malformed_or_nonobject_json(self):
        response = self.fetch("/api/preflight", method="POST", body=json.dumps({"client_id": "owner-page"}))
        self.assertEqual(response.code, 200)
        self.assertTrue(json.loads(response.body)["ok"])
        for body in ("{", "[]", "null", '"a string"'):
            with self.subTest(body=body):
                response = self.fetch("/api/preflight", method="POST", body=body)
                self.assertEqual(response.code, 400)
                result = json.loads(response.body)
                self.assertFalse(result["ok"])
                self.assertIn("error", result)

    def test_action_validation_failure_is_visible_not_http_success(self):
        response = self.fetch("/api/not_a_real_action", method="POST", body="{}")
        self.assertEqual(response.code, 400)
        self.assertEqual(json.loads(response.body)["error"], "无效测试操作")

    def test_remote_origin_is_rejected_for_api_and_media(self):
        for route in ("/api/state", "/media/materials/V01/video.mp4", "/"):
            response = self.fetch(route, headers={"Origin": "https://outside.invalid"})
            self.assertEqual(response.code, 403)

    def test_rebound_host_is_rejected(self):
        response = self.fetch("/api/state", headers={"Host": "outside.invalid"})
        self.assertEqual(response.code, 403)

    def test_media_range_returns_exact_requested_bytes(self):
        response = self.fetch("/media/materials/V01/video.mp4", headers={"Range": "bytes=10-19"})
        self.assertEqual(response.code, 206)
        self.assertEqual(response.body, self.media_bytes[10:20])
        self.assertEqual(response.headers["Content-Range"], "bytes 10-19/64")
        self.assertIn("video/mp4", response.headers["Content-Type"])

    def test_edited_local_page_invalidates_previous_etag(self):
        first = self.fetch("/")
        previous_etag = first.headers["Etag"]
        unchanged = self.fetch("/", headers={"If-None-Match": previous_etag})
        self.assertEqual(unchanged.code, 304)
        updated_html = "<html>中文模拟测试：页面文件已更新，必须重新载入内容</html>"
        (self.root / "web" / "index.html").write_text(updated_html, encoding="utf-8")
        updated = self.fetch("/", headers={"If-None-Match": previous_etag})
        self.assertEqual(updated.code, 200)
        self.assertNotEqual(updated.headers["Etag"], previous_etag)
        self.assertEqual(updated.body.decode("utf-8"), updated_html)

    def test_unlisted_media_and_arbitrary_project_files_are_not_served(self):
        for route in ("/media/materials/V01/unlisted.mp4", "/media/attention_video/01.mp4",
                      "/media/relax_video/01.mp4", "/media/private.txt", "/private.txt",
                      "/media/%2e%2e/private.txt", "/media/materials/V01/%2e%2e/%2e%2e/private.txt",
                      "/config/video_manifest.json", "/config/quizzes/V01.json"):
            with self.subTest(route=route):
                response = self.fetch(route)
                self.assertIn(response.code, (403, 404))
                self.assertNotEqual(response.body, b"never-serve-this")

    @gen_test
    async def test_websocket_initial_state_is_read_only_snapshot(self):
        connection = await websocket_connect(self.get_url("/ws?client_id=observer-page").replace("http:", "ws:"))
        try:
            initial = json.loads(await connection.read_message())
            self.assertEqual(initial, {"type": "state", "state": self.controller.state()})
            self.assertEqual(self.controller.actions, [])
        finally:
            connection.close()

    @gen_test
    async def test_protocol_ping_confirms_connected_page(self):
        pong = asyncio.get_running_loop().create_future()
        def record_contact(client_id):
            if not pong.done():
                pong.set_result(client_id)
        self.controller.page_contact = record_contact
        connection = await websocket_connect(self.get_url("/ws?client_id=test-owner").replace("http:", "ws:"))
        try:
            await connection.read_message()
            next(iter(self.controller.clients)).ping(b"")
            self.assertEqual(await asyncio.wait_for(pong, 2), "test-owner")
        finally:
            connection.close()

    @gen_test
    async def test_websocket_remote_origin_is_rejected(self):
        request = HTTPRequest(self.get_url("/ws?client_id=observer-page").replace("http:", "ws:"),
                              headers={"Origin": "https://outside.invalid"})
        with self.assertRaises(HTTPClientError) as raised:
            await websocket_connect(request)
        self.assertEqual(raised.exception.code, 403)

    def test_project_process_lock_prevents_second_server_until_release(self):
        with main.process_lock(self.root):
            with self.assertRaises(RuntimeError):
                with main.process_lock(self.root):
                    self.fail("A second project server must not acquire the same lock")
        with main.process_lock(self.root):
            pass


class RealControllerHttpTests(AsyncHTTPTestCase):
    """Public HTTP views use the real controller's sanitization rules."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mindflow-real-http-")
        self.root = Path(self.temporary.name)
        make_experiment_root(self.root)
        self.root_patch = patch.object(main, "ROOT", self.root)
        self.root_patch.start()
        self.controller = Controller(self.root, simulate=True)
        super().setUp()
        self.io_loop.run_sync(self.controller.initialize)

    def tearDown(self):
        try:
            self.io_loop.run_sync(self.controller.close)
            super().tearDown()
        finally:
            self.root_patch.stop()
            self.temporary.cleanup()

    def get_app(self):
        return main.make_app(self.controller)

    def test_state_and_preflight_do_not_publish_quiz_answers(self):
        state = self.fetch("/api/state")
        self.assertEqual(state.code, 200)
        preflight = self.fetch("/api/preflight", method="POST", body=json.dumps({
            "client_id": "http-test-owner", "participant_name": "测试姓名", "subject_id": "001",
            "round": 1, "high_video_id": "V01", "low_video_id": "V02",
        }))
        self.assertEqual(preflight.code, 200, preflight.body.decode("utf-8"))
        result = json.loads(preflight.body)
        self.assertEqual(result["sequence_group"], "A")
        self.assertEqual([block["condition"] for block in result["plan"]], ["H", "L"])
        for response in (state, preflight):
            self.assertNotIn(b"correct_option_id", response.body)
            self.assertNotIn(b"Private answer explanation", response.body)
        answer_file = self.fetch("/config/quizzes/V01.json")
        self.assertIn(answer_file.code, (403, 404))

    def test_actual_catalog_media_serves_range_but_not_arbitrary_files(self):
        response = self.fetch("/media/materials/V01/video.mp4", headers={"Range": "bytes=0-15"})
        self.assertEqual(response.code, 206)
        self.assertEqual(response.body, (self.root/"materials/V01/video.mp4").read_bytes()[:16])
        self.assertIn(self.fetch("/media/config/quizzes/V01.json").code, (403, 404))

    def test_high_latency_sync_returns_rejection_without_http_error(self):
        response = self.fetch('/api/sync', method='POST', body=json.dumps(dict(
            client_id='http-clock-owner', client_midpoint_ms=1000,
            server_monotonic_ns=self.controller.clock(), rtt_ms=319.7,
            probe_count=5, selection='minimum-rtt')))
        self.assertEqual(response.code, 200)
        result = json.loads(response.body)
        self.assertTrue(result['ok'])
        self.assertFalse(result['accepted'])
        self.assertFalse(result['has_usable_sync'])
        self.assertEqual(result['reason'], 'rtt_above_limit')
        self.assertNotIn('http-clock-owner', self.controller.syncs)


if __name__ == "__main__":
    unittest.main()

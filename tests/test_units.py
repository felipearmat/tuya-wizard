"""Unit tests for pure logic (run with `python -m unittest` or pytest).

They need homeassistant, pydantic and tinytuya importable (e.g. inside the HA
container or a dev venv with homeassistant installed). No network is used.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.tuya_wizard import cloud_block, companion, discovery  # noqa: E402
from custom_components.tuya_wizard.dp_mapper import map_dp  # noqa: E402
from custom_components.tuya_wizard.models import TuyaCredentials  # noqa: E402


class DpMapperTests(unittest.TestCase):
    def test_portuguese_name_from_code(self):
        dp = map_dp("134", schema={"code": "motion_switch", "type": "Boolean"})
        self.assertEqual(dp.name, "Detecção de movimento")
        self.assertEqual(dp.platform, "switch")

    def test_unknown_code_falls_back_to_title_case(self):
        dp = map_dp("999", schema={"code": "some_new_thing", "type": "Integer"})
        self.assertEqual(dp.name, "Some New Thing")
        self.assertEqual(dp.platform, "number")

    def test_enum_options(self):
        dp = map_dp("106", schema={"code": "motion_sensitivity", "type": "Enum", "values": {"range": ["0", "1", "2"]}})
        self.assertEqual(dp.select_options, {"0": "0", "1": "1", "2": "2"})


class DiscoveryTests(unittest.TestCase):
    def test_build_dps_skips_raw_and_long_payload_codes(self):
        schema = {
            "101": {"code": "basic_indicator", "type": "Boolean"},
            "115": {"code": "movement_detect_pic", "type": "Raw"},
            "185": {"code": "alarm_message", "type": "String"},
            "212": {"code": "initiative_message", "type": "Raw"},
            "124": {"code": "nightvision_mode", "type": "Enum", "values": {"range": ["auto"]}},
        }
        ids = [d.id for d in discovery._build_dps(schema, {})]
        self.assertEqual(ids, ["101", "124"])

    def test_list_homes_marks_unreadable(self):
        fake = mock.MagicMock()

        def req(path, query=None):
            if path == "/v2.0/cloud/thing/device":
                return {"result": [{"id": "a", "bindSpaceId": "1"}, {"id": "b", "bindSpaceId": "1"}, {"id": "c", "bindSpaceId": "2"}]}
            if path == "/v2.0/cloud/space/1":
                return {"result": {"name": "Casa"}}
            return {"success": False, "msg": "No space permission"}

        fake.cloudrequest.side_effect = req
        with mock.patch.object(discovery, "_cloud_client", return_value=fake):
            homes = discovery.list_homes(TuyaCredentials(access_id="x", access_secret="y"))
        self.assertEqual(homes[0], {"id": "1", "name": "Casa", "devices": 2, "readable": True})
        self.assertEqual(homes[1]["readable"], False)


class CompanionTests(unittest.TestCase):
    def _sync(self):
        with mock.patch.object(companion, "Store"):
            return companion.CompanionSync(mock.MagicMock())

    def test_in_sync_compares_ip_and_flags(self):
        s = self._sync()
        s.devices = {"d1": {"device_id": "d1", "ip": "192.0.2.10", "proxy_enabled": True, "privacy_blocked": False}}
        same = {"cameras": [{"device_id": "d1", "ip": "192.0.2.10", "proxy_enabled": True, "privacy_blocked": False}]}
        self.assertTrue(s._in_sync(same))
        self.assertFalse(s._in_sync({"cameras": []}))
        moved = {"cameras": [{"device_id": "d1", "ip": "192.0.2.11", "proxy_enabled": True, "privacy_blocked": False}]}
        self.assertFalse(s._in_sync(moved))


class LeakCheckTests(unittest.TestCase):
    def test_reports_leak_when_cloud_logged_after_block(self):
        fake = mock.MagicMock()
        fake.cloudrequest.return_value = {"success": True, "result": {"logs": [{"event_time": 2000, "code": "initiative_message"}]}}
        with mock.patch.object(cloud_block.tinytuya, "Cloud", return_value=fake):
            r = cloud_block.leak_check(TuyaCredentials(access_id="x", access_secret="y"), "d1", 1000)
        self.assertTrue(r["leaking"])
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["codes"], ["initiative_message"])

    def test_no_leak(self):
        fake = mock.MagicMock()
        fake.cloudrequest.return_value = {"success": True, "result": {"logs": []}}
        with mock.patch.object(cloud_block.tinytuya, "Cloud", return_value=fake):
            r = cloud_block.leak_check(TuyaCredentials(access_id="x", access_secret="y"), "d1", 1000)
        self.assertFalse(r["leaking"])


if __name__ == "__main__":
    unittest.main()


class FrigateCameraTests(unittest.TestCase):
    """Camera setup in Frigate: hardware choice, sub-stream, keeping manual tuning."""

    VAINFO_OK = {
        "return_code": 0,
        "stdout": "VAProfileH264Main               :\tVAEntrypointVLD\n"
                  "VAProfileHEVCMain               :\tVAEntrypointVLD\n",
    }

    def setUp(self):
        from custom_components.tuya_wizard import frigate_integration
        self.fi = frigate_integration

    def test_hwaccel_vaapi_when_decoder_exists(self):
        args, note = self.fi.choose_hwaccel(self.VAINFO_OK, "h264")
        self.assertEqual(args, "preset-vaapi")
        self.assertIn("VA-API", note)

    def test_hwaccel_software_without_vaapi(self):
        self.assertEqual(self.fi.choose_hwaccel({"return_code": 1, "stdout": ""}, "h264")[0], [])
        self.assertEqual(self.fi.choose_hwaccel(None, "h264")[0], [])

    def test_hwaccel_software_when_codec_not_decoded(self):
        vainfo = {"return_code": 0, "stdout": "VAProfileH264Main :\tVAEntrypointVLD\n"}
        self.assertEqual(self.fi.choose_hwaccel(vainfo, "hevc")[0], [])

    def test_build_config_uses_sub_stream_and_keeps_tuning(self):
        config = {"cameras": {"garagem": {
            "objects": {"track": ["person", "car"]},
            "record": {"enabled": True, "continuous": {"days": 0}},
            "detect": {"fps": 3},
        }}}
        self.fi.build_camera_config(config, "garagem", "rtsp://u:p@192.0.2.10:8554/stream0",
                                    "rtsp://u:p@192.0.2.10:8554/stream1", "preset-vaapi", (640, 360))
        cam = config["cameras"]["garagem"]
        self.assertEqual(cam["objects"], {"track": ["person", "car"]})
        self.assertEqual(cam["record"], {"enabled": True, "continuous": {"days": 0}})
        self.assertEqual(cam["detect"], {"fps": 3, "width": 640, "height": 360})
        self.assertEqual(cam["ffmpeg"]["hwaccel_args"], "preset-vaapi")
        self.assertEqual([i["roles"] for i in cam["ffmpeg"]["inputs"]], [["record"], ["detect"]])
        self.assertIn("garagem_sub", config["go2rtc"]["streams"])

    def test_build_config_without_sub_stream(self):
        config = {"go2rtc": {"streams": {"cam_sub": ["old"]}}}
        self.fi.build_camera_config(config, "cam", "rtsp://u:p@192.0.2.10:554/onvif1", None, [], (640, 360))
        self.assertNotIn("cam_sub", config["go2rtc"]["streams"])
        self.assertEqual(config["cameras"]["cam"]["ffmpeg"]["inputs"][0]["roles"], ["record", "detect"])
        self.assertTrue(config["cameras"]["cam"]["record"]["enabled"])

    def test_probe_waits_for_rtsp_and_finds_sub(self):
        calls = {"n": 0}
        now = [0.0]

        def probe(url):
            calls["n"] += 1
            if now[0] < 10:
                return []
            if url.endswith("/stream0"):
                return [{"codec_type": "video", "codec_name": "h264", "width": 2304, "height": 1296}]
            if url.endswith("/stream1"):
                return [{"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360}]
            return []

        def sleep(s):
            now[0] += s

        found = self.fi._probe_rtsp("192.0.2.10", "pw", wait_s=60, retry_s=5,
                                    probe=probe, sleep=sleep, clock=lambda: now[0])
        self.assertEqual((found["port"], found["path"], found["sub_path"]), (8554, "stream0", "stream1"))
        self.assertEqual(self.fi._detect_size(found), (640, 360))

    def test_probe_gives_up_after_wait(self):
        now = [0.0]
        found = self.fi._probe_rtsp("192.0.2.10", "pw", wait_s=20, retry_s=5, probe=lambda u: [],
                                    sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
        self.assertIsNone(found)
        self.assertLessEqual(now[0], 20)


class _FakeCamera:
    """Minimal tinytuya.Device stand-in for the camera local-enable profile."""

    def __init__(self, dps, answer_238):
        self.dps = dict(dps)
        self.answer_238 = answer_238
        self.writes = []

    def set_socketTimeout(self, _):
        pass

    def status(self):
        return {"dps": dict(self.dps)}

    def set_value(self, dp, value):
        self.writes.append((dp, value))
        if dp == 238:
            answer = self.answer_238(value)
            if '"res": "ok"' in answer:
                self.dps["239"] = True
            return {"dps": {"238": answer}}
        self.dps[str(dp)] = value
        return {"dps": {str(dp): value}}


class LocalEnableTests(unittest.TestCase):
    def setUp(self):
        from custom_components.tuya_wizard import local_enable
        from custom_components.tuya_wizard.models import DeviceInfo
        self.le = local_enable
        self.device = DeviceInfo(device_id="abcdefgh1234", name="Cam", slug="cam", ip="192.0.2.10",
                                 local_key="k", category="sp")

    def _run(self, fake):
        with mock.patch.object(self.le.tinytuya, "Device", return_value=fake):
            return {r.step: r for r in self.le.apply(self.device, "segredo")}

    def test_password_ok_is_reported(self):
        fake = _FakeCamera({"237": False, "239": False}, lambda v: '{"res": "ok"}')
        res = self._run(fake)
        self.assertEqual(res["Definir senha ONVIF"].status, "ok")
        self.assertIn("confirmou", res["Definir senha ONVIF"].detail)

    def test_password_skipped_when_already_set(self):
        fake = _FakeCamera({"237": True, "239": True}, lambda v: '{"res": "ok"}')
        res = self._run(fake)
        self.assertEqual(res["Definir senha ONVIF"].status, "skip")
        self.assertFalse(any(dp == 238 for dp, _ in fake.writes))

    def test_wrong_old_password_is_an_error(self):
        fake = _FakeCamera({"237": False, "239": False}, lambda v: '{"errcode": 1}')
        res = self._run(fake)
        self.assertEqual(res["Definir senha ONVIF"].status, "error")
        self.assertIn("senha antiga", res["Definir senha ONVIF"].detail)

    def test_warns_when_239_stays_false(self):
        fake = _FakeCamera({"237": False, "239": False}, lambda v: "")
        fake.answer_238 = lambda v: ""  # camera accepts silently and keeps DP 239 false
        res = self._run(fake)
        self.assertEqual(res["Definir senha ONVIF"].status, "warn")
        self.assertIn("Smart Life", res["Definir senha ONVIF"].detail)

r"""tools/zeus_l5 的自动化单测（仅标准库 unittest + numpy）。

运行（仓库根目录）：
    python -m unittest discover -s tools\zeus_l5 -p "test_*.py" -v

覆盖：
  * zeus_frame.LocalFrame 经纬度/局部坐标往返、UE 厘米轴序；
  * Terrain 双线性插值（中心 10 m）与域外返回 0；
  * make_l5_spec.py --demo 的不变量（12 栋 / 180000 高斯 / PLY 44,641,531 B /
    62 个 property / trained_radiance_field=false）；
  * 两次 --demo 的 PLY sha256 可复现；
  * --unit cm 的 Z 范围约 [0, 4200] 且与米制结果严格同源。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import make_l5_spec  # noqa: E402  （脚本自身也会把 HERE 放进 sys.path）
import zeus_frame  # noqa: E402

# README 中锁定的不变量
DEMO_BUILDINGS = 12
GAUSSIAN_COUNT = 180000
PLY_HEADER_BYTES = 1531
PLY_PAYLOAD_BYTES = GAUSSIAN_COUNT * 62 * 4
PLY_TOTAL_BYTES = PLY_HEADER_BYTES + PLY_PAYLOAD_BYTES  # 44,641,531
PROPERTY_COUNT = 62

EXPECTED_PROPERTIES = (
    ["x", "y", "z", "nx", "ny", "nz", "f_dc_0", "f_dc_1", "f_dc_2"]
    + [f"f_rest_{i}" for i in range(45)]
    + ["opacity", "scale_0", "scale_1", "scale_2",
       "rot_0", "rot_1", "rot_2", "rot_3"]
)


def _grid_lonlat(meta, col, row):
    """把地形网格的（列, 行）浮点索引换成经纬度。"""
    step = float(meta["tileDeg"]) / int(meta["tseg"])
    return (
        float(meta["dom"]["lon0"]) + col * step,
        float(meta["dom"]["lat1"]) - row * step,
    )


def _make_terrain():
    """与 zeus_frame.selftest 相同的 3x3 地形：只有中心节点高 10 m。"""
    frame = zeus_frame.LocalFrame()
    meta = {
        "dom": {"lon0": 139.48, "lon1": 140.00, "lat0": 35.46, "lat1": 35.86},
        "tileDeg": 0.04,
        "tseg": 1,
        "ncol": 3,
        "nrow": 3,
        "unit": "dm",
        "row0": "north",
        "origin": {
            "lon": zeus_frame.TOKYO_ORIGIN_LON,
            "lat": zeus_frame.TOKYO_ORIGIN_LAT,
            "kx": frame.kx,
            "ky": frame.ky,
        },
    }
    zz = np.zeros((3, 3), dtype=np.float32)
    zz[1, 1] = 10.0
    terrain = zeus_frame.Terrain(meta, zz, np.zeros((3, 3), dtype=np.uint8))
    return frame, meta, terrain


def _read_ply(path):
    """拆出 PLY 头与 (n, 62) 的 float32 数据视图。"""
    raw = Path(path).read_bytes()
    marker = b"end_header\n"
    end = raw.index(marker) + len(marker)
    header = raw[:end].decode("ascii")
    data = np.frombuffer(raw[end:], dtype="<f4").reshape(-1, PROPERTY_COUNT)
    return raw, header, end, data


class TestZeusFrame(unittest.TestCase):
    """zeus_frame.py：坐标往返 + 轴序 + 地形插值。"""

    def test_wgs84_local_roundtrip_scalar(self):
        frame = zeus_frame.LocalFrame()
        cases = [
            (zeus_frame.TOKYO_ORIGIN_LON, zeus_frame.TOKYO_ORIGIN_LAT),
            (139.7530, 35.6655),
            (139.7000, 35.6000),
            (139.8000, 35.7200),
        ]
        for lon, lat in cases:
            with self.subTest(lon=lon, lat=lat):
                x, z = frame.to_local(lon, lat)
                lon2, lat2 = frame.to_wgs84(x, z)
                self.assertAlmostEqual(float(lon2), lon, delta=1e-9)
                self.assertAlmostEqual(float(lat2), lat, delta=1e-9)

        # 原点必须映射到 (0, 0)
        x0, z0 = frame.to_local(frame.lon0, frame.lat0)
        self.assertAlmostEqual(float(x0), 0.0, delta=1e-9)
        self.assertAlmostEqual(float(z0), 0.0, delta=1e-9)

    def test_wgs84_local_roundtrip_array(self):
        frame = zeus_frame.LocalFrame()
        lons = np.array([139.7525, 139.7530, 139.7600, 139.7400])
        lats = np.array([35.6650, 35.6655, 35.6700, 35.6600])
        x, z = frame.to_local(lons, lats)
        self.assertEqual(x.shape, lons.shape)
        self.assertEqual(z.shape, lats.shape)
        lon2, lat2 = frame.to_wgs84(x, z)
        np.testing.assert_allclose(lon2, lons, rtol=0.0, atol=1e-9)
        np.testing.assert_allclose(lat2, lats, rtol=0.0, atol=1e-9)

    def test_to_ue_cm_axis_order_and_origin(self):
        frame = zeus_frame.LocalFrame()
        # ZEUS (x 东, y 上, z 南, m) -> UE (X 东, Y 南, Z 上, cm)
        east = [float(v) for v in frame.to_ue_cm(1.0, 0.0, 0.0)]
        south = [float(v) for v in frame.to_ue_cm(0.0, 0.0, 1.0)]
        up = [float(v) for v in frame.to_ue_cm(0.0, 1.0, 0.0)]
        np.testing.assert_allclose(east, [100.0, 0.0, 0.0])
        np.testing.assert_allclose(south, [0.0, 100.0, 0.0])
        np.testing.assert_allclose(up, [0.0, 0.0, 100.0])

        # 原点偏移应加到每个轴；同时核对 selftest 的样例
        got = [float(v) for v in frame.to_ue_cm(10.0, 5.0, -2.0,
                                                origin_cm=(100.0, 200.0, 300.0))]
        np.testing.assert_allclose(got, [1100.0, 0.0, 800.0])

    def test_ue_cm_roundtrip_through_wgs84(self):
        frame = zeus_frame.LocalFrame()
        lon, lat = 139.7530, 35.6655
        x, z = frame.to_local(lon, lat)
        ux, uy, _uz = frame.to_ue_cm(x, 0.0, z)
        # 反解 UE 厘米：X=东，Y=南
        lon2, lat2 = frame.to_wgs84(float(ux) / 100.0, float(uy) / 100.0)
        self.assertAlmostEqual(float(lon2), lon, delta=1e-9)
        self.assertAlmostEqual(float(lat2), lat, delta=1e-9)

    def test_terrain_bilinear_center_and_zero_edges(self):
        frame, meta, terrain = _make_terrain()

        lon_c, lat_c = _grid_lonlat(meta, 1.0, 1.0)
        xc, zc = frame.to_local(lon_c, lat_c)
        self.assertAlmostEqual(terrain.height_at(float(xc), float(zc)),
                               10.0, delta=1e-6)

        # 中心与左侧 0 节点正中间 -> 双线性应得 5 m（排除最近邻）
        lon_h, lat_h = _grid_lonlat(meta, 0.5, 1.0)
        xh, zh = frame.to_local(lon_h, lat_h)
        self.assertAlmostEqual(terrain.height_at(float(xh), float(zh)),
                               5.0, delta=1e-6)

        # 角点是 0
        lon_e, lat_e = _grid_lonlat(meta, 0.0, 0.0)
        xe, ze = frame.to_local(lon_e, lat_e)
        self.assertAlmostEqual(terrain.height_at(float(xe), float(ze)),
                               0.0, delta=1e-6)

        # 域外返回 0（与 city.js heightAt 一致）
        lon_out, lat_out = _grid_lonlat(meta, -0.5, -0.5)
        xo, zo = frame.to_local(lon_out, lat_out)
        self.assertEqual(terrain.height_at(float(xo), float(zo)), 0.0)

    def test_terrain_height_array_matches_scalar(self):
        frame, meta, terrain = _make_terrain()
        lon_c, lat_c = _grid_lonlat(meta, 1.0, 1.0)
        xc, zc = frame.to_local(lon_c, lat_c)
        arr = terrain.height_at(np.array([xc, xc]), np.array([zc, zc]))
        self.assertEqual(np.asarray(arr).shape, (2,))
        np.testing.assert_allclose(arr, [10.0, 10.0], atol=1e-6)


class TestMakeL5SpecDemo(unittest.TestCase):
    """make_l5_spec.py --demo 的产物不变量、可复现性与 cm 轴序。"""

    _runs = None
    _tmpdir = None

    @classmethod
    def _demo(cls, tag, unit):
        out = Path(cls._tmpdir.name) / tag
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = make_l5_spec.main(
                ["--demo", "--out", str(out), "--unit", unit]
            )
        if rc != 0:
            raise AssertionError(f"--demo {tag} 返回 {rc}")
        payload = json.loads(buf.getvalue())
        ply = out / "gaussians.ply"
        scene = json.loads((out / "l5_scene.json").read_text(encoding="utf-8"))
        l4 = json.loads((out / "l4_block.json").read_text(encoding="utf-8"))
        ply_sha = hashlib.sha256(ply.read_bytes()).hexdigest()
        return {
            "out": out,
            "unit": unit,
            "stdout": payload,
            "ply": ply,
            "scene": scene,
            "l4": l4,
            "sha": ply_sha,
        }

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="zeus_l5_test_")
        # 两次米制 --demo 用于可复现性；一次 cm 用于轴序/量程
        cls._runs = {
            "m1": cls._demo("m1", "m"),
            "m2": cls._demo("m2", "m"),
            "cm": cls._demo("cm", "cm"),
        }

    @classmethod
    def tearDownClass(cls):
        if cls._tmpdir is not None:
            cls._tmpdir.cleanup()
            cls._tmpdir = None

    def test_demo_stdout_and_scene_invariants(self):
        for tag, run in self._runs.items():
            with self.subTest(tag=tag):
                payload = run["stdout"]
                self.assertEqual(payload["buildings"], DEMO_BUILDINGS)
                self.assertEqual(payload["gaussians"], GAUSSIAN_COUNT)
                self.assertEqual(payload["ply_bytes"], PLY_TOTAL_BYTES)
                self.assertEqual(payload["unit"], run["unit"])
                self.assertFalse(payload["flags"]["trained_radiance_field"])
                self.assertTrue(payload["flags"]["inferred_facades"])

                scene = run["scene"]
                self.assertEqual(scene["gaussians"]["count"], GAUSSIAN_COUNT)
                self.assertEqual(scene["gaussians"]["format"], "3dgs_ply_v1")
                self.assertEqual(scene["gaussians"]["file"], "gaussians.ply")
                self.assertEqual(scene["l4_source"]["building_count"],
                                 DEMO_BUILDINGS)
                self.assertFalse(scene["provenance"]["trained_radiance_field"])
                self.assertTrue(scene["provenance"]["inferred_facades"])
                self.assertIsNone(scene["provenance"]["val_psnr_db"])
                self.assertEqual(len(run["l4"]["buildings"]), DEMO_BUILDINGS)

                if run["unit"] == "m":
                    self.assertEqual(scene["gaussians"]["scale_unit"], "m")
                    self.assertEqual(scene["gaussians"]["coordinate_system"],
                                     "zeus_local_m")
                else:
                    self.assertEqual(scene["gaussians"]["scale_unit"], "cm")
                    self.assertEqual(scene["gaussians"]["coordinate_system"],
                                     "ue_lhs_zup_cm")

    def test_ply_header_has_62_properties_and_fixed_size(self):
        for tag, run in self._runs.items():
            with self.subTest(tag=tag):
                raw, header, header_bytes, data = _read_ply(run["ply"])
                self.assertEqual(header_bytes, PLY_HEADER_BYTES)
                self.assertEqual(len(raw), PLY_TOTAL_BYTES)
                self.assertEqual(len(raw), PLY_HEADER_BYTES + PLY_PAYLOAD_BYTES)

                lines = header.splitlines()
                self.assertEqual(lines[0], "ply")
                self.assertEqual(lines[1], "format binary_little_endian 1.0")
                self.assertEqual(lines[2], f"element vertex {GAUSSIAN_COUNT}")
                self.assertEqual(lines[-1], "end_header")

                props = [ln.split() for ln in lines if ln.startswith("property ")]
                self.assertEqual(len(props), PROPERTY_COUNT)
                self.assertTrue(all(p[0] == "property" and p[1] == "float"
                                    for p in props))
                self.assertEqual([p[2] for p in props], EXPECTED_PROPERTIES)
                self.assertEqual(data.shape, (GAUSSIAN_COUNT, PROPERTY_COUNT))
                self.assertEqual(data.dtype, np.dtype("<f4"))

    def test_demo_ply_sha256_is_reproducible(self):
        m1, m2 = self._runs["m1"], self._runs["m2"]
        self.assertEqual(m1["sha"], m2["sha"])
        self.assertEqual(len(m1["sha"]), 64)
        self.assertEqual(m1["scene"]["gaussians"]["sha256"], m1["sha"])
        self.assertEqual(m2["scene"]["gaussians"]["sha256"], m2["sha"])
        self.assertEqual(m1["stdout"]["ply_bytes"], m2["stdout"]["ply_bytes"])
        # l4_block.json 无时间戳，两次输出应一致
        self.assertEqual(m1["l4"], m2["l4"])

    def test_unit_cm_z_range_and_axis_mapping(self):
        m_run = self._runs["m1"]
        cm_run = self._runs["cm"]
        _raw_m, _header_m, _off_m, m_data = _read_ply(m_run["ply"])
        _raw_cm, _header_cm, _off_cm, cm_data = _read_ply(cm_run["ply"])

        z_cm = cm_data[:, 2]
        # Z 轴 = 向上（米制 y），最高楼 42 m -> 4200 cm
        self.assertGreaterEqual(float(z_cm.min()), 0.0)
        self.assertLessEqual(float(z_cm.max()), 4200.0 + 1e-3)
        self.assertAlmostEqual(float(z_cm.max()), 4200.0, delta=1e-3)
        self.assertLess(float(z_cm.min()), 1.0)  # 墙面贴近 0

        # 米制 -> UE 厘米：列序 x,y,z -> x,z,y，再 ×100；两次采样同种子
        expected_pos = m_data[:, [0, 2, 1]] * 100.0
        np.testing.assert_allclose(cm_data[:, :3], expected_pos,
                                   rtol=1e-6, atol=1e-3)
        expected_nrm = m_data[:, [3, 5, 4]]
        np.testing.assert_allclose(cm_data[:, 3:6], expected_nrm,
                                   rtol=1e-6, atol=1e-6)

        # 米制第 1 列（y 上）仍约 [0, 42]；第 2 列是 z 南，可为负
        self.assertGreaterEqual(float(m_data[:, 1].min()), 0.0)
        self.assertLessEqual(float(m_data[:, 1].max()), 42.0 + 1e-4)


if __name__ == "__main__":
    unittest.main(verbosity=2)

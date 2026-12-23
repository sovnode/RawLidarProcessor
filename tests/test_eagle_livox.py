"""Unit tests for Eagle LiDAR (Livox CustomMsg) and Insta360 X4/X6 camera integration."""
import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import yaml
import numpy as np

from raven_app.bag_io import cloud_payload, export_bags, livox_scan
from raven_app.config import get_app_root


class TestEagleLivoxIntegration(unittest.TestCase):

    def test_livox_custom_msg_binary_unpacking(self):
        """Test high-performance direct buffer unpacking of Livox CustomMsg points."""
        point_count = 100
        points_data = bytearray()
        for i in range(point_count):
            offset_ns = i * 10000  # 10 microseconds step
            x = float(i * 0.1)
            y = float(-i * 0.05)
            z = float(i * 0.02)
            reflectivity = min(255, i)
            tag = 0
            line = i % 4
            # Struct: <u4 offset_time, <f4 x, <f4 y, <f4 z, u1 reflectivity, u1 tag, u1 line
            points_data += struct.pack('<IfffBBB', offset_ns, x, y, z, reflectivity, tag, line)

        frame_id_bytes = b"livox_frame"
        buf = bytearray()
        # Header: seq(4), stamp_sec(4), stamp_nsec(4) = 12 bytes
        buf += struct.pack('<III', 1, 1000, 500000)
        # frame_id: len(4) + string bytes
        buf += struct.pack('<I', len(frame_id_bytes)) + frame_id_bytes
        # timebase(8), point_num(4), lidar_id(1), rsvd(3) = 16 bytes
        buf += struct.pack('<QIB3s', 1000000500000, point_count, 0, b'\x00\x00\x00')
        # points array vector length (4)
        buf += struct.pack('<I', point_count)
        # array of point structs (point_count * 19 bytes)
        buf += points_data

        # Test cloud_payload with raw bytes
        cloud_bytes, count = cloud_payload(None, raw=bytes(buf), msgtype='livox_ros_driver2/msg/CustomMsg')
        self.assertEqual(count, point_count)
        self.assertEqual(len(cloud_bytes), point_count * 20)  # 5 floats per point

        pts = np.frombuffer(cloud_bytes, dtype='<f4').reshape(-1, 5)
        # Check first point: x, y, z, intensity, curvature
        self.assertAlmostEqual(float(pts[0, 0]), 0.0, places=4)
        self.assertAlmostEqual(float(pts[0, 1]), 0.0, places=4)
        self.assertAlmostEqual(float(pts[0, 2]), 0.0, places=4)
        self.assertAlmostEqual(float(pts[0, 4]), 0.0, places=4)

        # Check last point
        self.assertAlmostEqual(float(pts[-1, 0]), (point_count - 1) * 0.1, places=4)
        self.assertAlmostEqual(float(pts[-1, 4]), (99 * 10000) * 1e-6, places=4)

    @staticmethod
    def message(seconds, count, seed=0):
        """A Livox CustomMsg as ROS 1 stores it."""
        rng = np.random.default_rng(seed)
        points = np.zeros(count, dtype=[('t', '<u4'), ('at', '<f4', 3), ('reflectivity', 'u1'), ('tag', 'u1'), ('line', 'u1')])
        points['t'], points['at'] = np.sort(rng.integers(0, 100_000_000, count)), rng.normal(0, 5, (count, 3))
        points['reflectivity'], points['tag'], points['line'] = rng.integers(0, 256, count), 16, rng.integers(0, 4, count)
        sec = int(seconds)
        return (struct.pack('<IIII', seed, sec, round((seconds - sec) * 1e9), 11) + b'livox_frame'
                + struct.pack('<QIB3xI', int(seconds * 1e9), count, 0, count) + points.tobytes())

    def test_fast_reader_gives_the_same_scan(self):
        raw = self.message(1000.5, 500)
        seconds, payload, count = livox_scan(raw)
        self.assertAlmostEqual(seconds, 1000.5, places=6)
        self.assertEqual((payload, count), cloud_payload(None, raw=raw, msgtype='livox_ros_driver2/msg/CustomMsg'))
        self.assertEqual(livox_scan(self.message(1.0, 0))[1:], (b'', 0))

    def test_fast_reader_declines_what_it_does_not_know(self):
        raw = self.message(1000.5, 50)
        for bad in (b'', raw[:10], raw[:40], raw[:-1], raw + b'\0', raw[:12] + struct.pack('<I', 5000) + raw[16:]):
            self.assertIsNone(livox_scan(bad))

    def test_export_is_the_same_with_and_without_the_fast_reader(self):
        from rosbags.rosbag1 import Writer
        from rosbags.typesys import Stores, get_types_from_msg, get_typestore
        store = get_typestore(Stores.ROS1_NOETIC)
        point = 'uint32 offset_time\nfloat32 x\nfloat32 y\nfloat32 z\nuint8 reflectivity\nuint8 tag\nuint8 line\n'
        custom = ('std_msgs/Header header\nuint64 timebase\nuint32 point_num\nuint8 lidar_id\nuint8[3] rsvd\n'
                  'livox_ros_driver2/CustomPoint[] points\n')
        store.register({**get_types_from_msg(point, 'livox_ros_driver2/msg/CustomPoint'),
                        **get_types_from_msg(custom, 'livox_ros_driver2/msg/CustomMsg')})
        Imu, Header, Time, Quaternion, Vector3 = (store.types[name] for name in (
            'sensor_msgs/msg/Imu', 'std_msgs/msg/Header', 'builtin_interfaces/msg/Time', 'geometry_msgs/msg/Quaternion',
            'geometry_msgs/msg/Vector3'))
        with tempfile.TemporaryDirectory() as folder:
            bag = Path(folder) / 'LIDAR.bag'
            with Writer(bag) as writer:
                lidar = writer.add_connection('/livox/lidar', 'livox_ros_driver2/msg/CustomMsg', typestore=store)
                imu = writer.add_connection('/livox/imu', Imu.__msgtype__, typestore=store)
                for i in range(20):
                    seconds = 1000 + 0.1 * i
                    writer.write(lidar, int(seconds * 1e9), self.message(seconds, 30 + i, i))
                    message = Imu(Header(i, Time(int(seconds), round(seconds % 1 * 1e9)), 'imu'), Quaternion(0, 0, 0, 1),
                                  np.zeros(9), Vector3(0, 0, 0.1), np.zeros(9), Vector3(0, 0, 9.8), np.zeros(9))
                    writer.write(imu, int(seconds * 1e9), store.serialize_ros1(message, Imu.__msgtype__))
            fast, slow = io.BytesIO(), io.BytesIO()
            with patch('raven_app.bag_io.livox_scan', wraps=livox_scan) as used:
                export_bags([bag], fast, lidar_topic='/livox/lidar', imu_topic='/livox/imu')
                self.assertEqual(used.call_count, 20)
            with patch('raven_app.bag_io.livox_scan', return_value=None):
                export_bags([bag], slow, lidar_topic='/livox/lidar', imu_topic='/livox/imu')
        self.assertGreater(len(fast.getvalue()), 20 * 30 * 20)
        self.assertEqual(fast.getvalue(), slow.getvalue())

    def test_eagle_config_files_exist_and_valid(self):
        """Verify that eagle.yaml and rig_profile_eagle.json exist and are well-formed."""
        root = get_app_root()

        # Check FAST-LIVO2 config
        flv2_eagle = root / "FAST-LIVO2" / "config" / "eagle.yaml"
        self.assertTrue(flv2_eagle.is_file(), f"Missing {flv2_eagle}")
        with open(flv2_eagle, 'r', encoding='utf-8') as f:
            cfg = yaml.safe_load(f)
        self.assertEqual(cfg.get('preprocess', {}).get('lidar_type'), 1)
        self.assertEqual(cfg.get('common', {}).get('lid_topic'), '/livox/lidar')
        self.assertEqual(cfg.get('common', {}).get('imu_topic'), '/livox/imu')

        # Check Rig Profile config
        rig_eagle = root / "configs" / "rig_profile_eagle.json"
        self.assertTrue(rig_eagle.is_file(), f"Missing {rig_eagle}")
        with open(rig_eagle, 'r', encoding='utf-8') as f:
            rig = json.load(f)
        self.assertEqual(rig.get('scanner'), 'Eagle_LiDAR')
        self.assertEqual(rig.get('topics', {}).get('lidar'), '/livox/lidar')
        self.assertEqual(rig.get('topics', {}).get('imu'), '/livox/imu')
        self.assertIn('T_lidar_to_cam0_rigid_4x4', rig)
        self.assertIn('T_lidar_to_cam1_rigid_4x4', rig)


if __name__ == '__main__':
    unittest.main()

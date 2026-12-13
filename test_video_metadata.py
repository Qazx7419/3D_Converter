import unittest

from video_metadata import format_frame_rate, get_video_frame_rate


class VideoFrameRateTests(unittest.TestCase):
    def test_parses_fractional_average_frame_rate(self):
        fps = get_video_frame_rate({"avg_frame_rate": "30000/1001", "r_frame_rate": "30/1"})
        self.assertAlmostEqual(fps, 29.97002997, places=6)

    def test_parses_common_integer_frame_rates(self):
        for value in ("25/1", "50/1", "60/1"):
            with self.subTest(value=value):
                self.assertEqual(get_video_frame_rate({"avg_frame_rate": value}), float(value.split("/")[0]))

    def test_falls_back_to_nominal_rate_when_average_is_unavailable(self):
        self.assertEqual(
            get_video_frame_rate({"avg_frame_rate": "0/0", "r_frame_rate": "60000/1001"}),
            60000 / 1001,
        )

    def test_returns_none_for_unknown_rate(self):
        self.assertIsNone(get_video_frame_rate({"avg_frame_rate": "N/A", "r_frame_rate": "0/0"}))

    def test_formats_rate_for_russian_interface(self):
        self.assertEqual(format_frame_rate(29.97002997), "29,97")
        self.assertEqual(format_frame_rate(50.0), "50")
        self.assertEqual(format_frame_rate(None), "—")


if __name__ == "__main__":
    unittest.main()

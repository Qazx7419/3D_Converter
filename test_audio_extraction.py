import unittest

from audio_extraction import audio_extension_for, build_audio_extraction_command


class AudioExtractionTests(unittest.TestCase):
    def test_extensions_follow_selected_save_mode(self):
        self.assertEqual(audio_extension_for("eac3", "1"), ".eac3")
        self.assertEqual(audio_extension_for("aac", "1"), ".m4a")
        self.assertEqual(audio_extension_for("pcm_s24le", "1"), ".wav")
        self.assertEqual(audio_extension_for("eac3", "2"), ".ac3")
        self.assertEqual(audio_extension_for("aac", "3"), ".wav")

    def test_original_format_extraction_without_interval(self):
        command = build_audio_extraction_command(
            "ffmpeg", "input.mkv", "track.mka", 2, "1"
        )
        self.assertEqual(command[command.index("-i") + 1], "input.mkv")
        self.assertEqual(command[command.index("-map") + 1], "0:2")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertNotIn("-ss", command)
        self.assertNotIn("-t", command)

    def test_interval_is_applied_to_extracted_track(self):
        command = build_audio_extraction_command(
            "ffmpeg", "input.mkv", "track.ac3", 4, "2",
            start_seconds=90, duration_seconds=75,
        )
        self.assertEqual(command[command.index("-ss") + 1], "90")
        self.assertEqual(command[command.index("-t") + 1], "75")
        self.assertGreater(command.index("-ss"), command.index("-i"))
        self.assertEqual(command[command.index("-c:a") + 1], "ac3")
        self.assertEqual(command[command.index("-b:a") + 1], "448k")

    def test_wav_extraction_uses_pcm_s16le(self):
        command = build_audio_extraction_command(
            "ffmpeg", "input.mkv", "track.wav", 0, "3",
            start_seconds=0, duration_seconds=20,
        )
        self.assertEqual(command[command.index("-c:a") + 1], "pcm_s16le")
        self.assertEqual(command[command.index("-t") + 1], "20")

    def test_invalid_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            build_audio_extraction_command(
                "ffmpeg", "input.mkv", "track.mka", 0, "4"
            )

    def test_non_positive_duration_is_rejected(self):
        with self.assertRaises(ValueError):
            build_audio_extraction_command(
                "ffmpeg", "input.mkv", "track.mka", 0, "1",
                start_seconds=0, duration_seconds=0,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)

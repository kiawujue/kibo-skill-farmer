import json
import tempfile
import unittest
from pathlib import Path

import ocr_region_check as calibration
import select_pets


class ResolutionScalingTests(unittest.TestCase):
    def test_supported_16_by_9_resolutions(self):
        for size in ((1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                self.assertEqual(calibration.validate_resolution(size), size)

    def test_rejects_invalid_or_non_16_by_9_resolutions(self):
        for size in ((2560, 1600), (0, 1080), ("1920", 1080)):
            with self.subTest(size=size), self.assertRaises(ValueError):
                calibration.validate_resolution(size)

    def test_scales_regions_and_pet_points_in_both_directions(self):
        reference_regions = {
            "pet_page_number": (1440, 120, 1545, 168),
            "pet_list": (0, 80, 900, 800),
        }
        high_resolution_regions = {
            "pet_page_number": (1920, 160, 2060, 224),
            "pet_list": (0, 107, 1200, 1067),
        }

        self.assertEqual(
            calibration.scale_regions(
                reference_regions, (1920, 1080), (2560, 1440),
            ),
            high_resolution_regions,
        )
        self.assertEqual(
            calibration.scale_regions(
                high_resolution_regions, (2560, 1440), (1920, 1080),
            ),
            reference_regions,
        )
        self.assertEqual(
            calibration.scale_point((1440, 810), (1920, 1080), (2560, 1440)),
            (1920, 1080),
        )

    def test_load_config_scales_saved_regions_to_detected_client_size(self):
        report = {
            "window": {
                "title": "Test game",
                "client_width": 1920,
                "client_height": 1080,
            },
            "coordinate_space": "window_client_pixels",
            "regions": {
                "pet_page_number": {
                    "left": 1440,
                    "top": 120,
                    "width": 105,
                    "height": 48,
                },
                "pet_list": {
                    "left": 0,
                    "top": 80,
                    "width": 900,
                    "height": 720,
                },
            },
        }

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "regions.json"
            config_path.write_text(json.dumps(report), encoding="utf-8")

            title, size, regions = select_pets.load_config(
                config_path, target_size=(2560, 1440),
            )

        self.assertEqual(title, "Test game")
        self.assertEqual(size, (2560, 1440))
        self.assertEqual(regions["pet_page_number"], (1920, 160, 2060, 224))
        self.assertEqual(regions["pet_list"], (0, 107, 1200, 1067))


if __name__ == "__main__":
    unittest.main()
import importlib.util
import sys
import unittest
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
COMFY_ROOT = ROOT.parents[1]
sys.path.insert(0, str(COMFY_ROOT))
SPEC = importlib.util.spec_from_file_location(
    "skeba_h3_video_forensics_test", ROOT / "h3_video_forensics.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ContactSheetLayoutTests(unittest.TestCase):
    def test_six_images_fill_16_by_9_canvas_without_empty_cells(self):
        colors = [(index * 30, 20, 40) for index in range(6)]
        tiles = [(Image.new("RGB", (160, 90), color), f"{index}s")
                 for index, color in enumerate(colors)]
        sheet = MODULE.make_sheet(tiles, (160, 90), False, False, "16:9")
        self.assertEqual(tuple(sheet.shape), (360, 640, 3))
        self.assertEqual(MODULE._grid_shape(6, 16 / 9, 16 / 9), (2, 3))
        for row in range(2):
            for column in range(3):
                index = row * 3 + column
                pixel = sheet[round((row + 0.5) * 180),
                              round((column + 0.5) * 640 / 3)]
                self.assertAlmostEqual(float(pixel[0]), colors[index][0] / 255, places=5)

    def test_partial_and_full_pages_share_one_batch_shape(self):
        for count in (1, 6, 13, 16):
            tiles = [(Image.new("RGB", (160, 90), "white"), "0s") for _ in range(count)]
            sheet = MODULE.make_sheet(tiles, (160, 90), True, False, "16:9")
            self.assertEqual(tuple(sheet.shape), (360, 640, 3))

    def test_unused_grid_cells_are_black_and_all_cells_equal(self):
        tiles = [(Image.new("RGB", (160, 90), "white"), "0s") for _ in range(13)]
        self.assertEqual(MODULE._grid_shape(13, 16 / 9, 16 / 9), (4, 4))
        sheet = MODULE.make_sheet(tiles, (160, 90), False, False, "16:9")
        self.assertEqual(sheet[315, 560].tolist(), [0.0, 0.0, 0.0])
        self.assertEqual(sheet[315, 80].tolist(), [1.0, 1.0, 1.0])

    def test_portrait_ratio(self):
        tiles = [(Image.new("RGB", (90, 160), "white"), "0s") for _ in range(6)]
        sheet = MODULE.make_sheet(tiles, (90, 160), False, False, "9:16")
        self.assertEqual(tuple(sheet.shape), (1138, 640, 3))


if __name__ == "__main__":
    unittest.main()

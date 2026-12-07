import unittest

from isoplay import bluray

TRACKS = [{"type": "video", "id": 1, "src-id": 0x1011, "demux-w": 1920, "demux-h": 1080},
          {"type": "video", "id": 2, "src-id": 0x1B00},
          {"type": "audio", "id": 1, "src-id": 0x1100, "selected": True},
          {"type": "audio", "id": 2, "src-id": 0x1A00}]


class PipGraph(unittest.TestCase):
    def test_off(self):
        self.assertEqual(bluray.pip_graph(0, False, 0, TRACKS), "")
        self.assertEqual(bluray.pip_graph(-1, False, -1, TRACKS), "")  # out-of-mux never arrives

    def test_pip_and_commentary(self):
        self.assertEqual(bluray.pip_graph(0x1B00, False, 0x1A00, TRACKS),
                         "[vid1][vid2]overlay=W-w-W/20:H/20:eof_action=pass[vo];"
                         "[aid1][aid2]amix=inputs=2:normalize=0:duration=first[ao]")

    def test_full_screen_video_only(self):
        self.assertEqual(bluray.pip_graph(0x1B00, True, 0, TRACKS),
                         "[vid2]scale=1920:1080[p];[vid1][p]overlay=0:0:eof_action=pass[vo];[aid1]anull[ao]")


if __name__ == "__main__":
    unittest.main()

"""通过真实H.264解码验证Qt帧路径；网络入口替换为本地合成视频。"""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import unittest
from unittest.mock import patch
import av
from PySide6.QtWidgets import QApplication
from bedside_monitor.video import BedsideDecoder

APP = QApplication.instance() or QApplication([])


class DecoderContracts(unittest.TestCase):
    def test_real_h264_decode_is_video_only_and_clears_url_on_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            filename = folder + '/synthetic.mp4'
            with av.open(filename, 'w') as output:
                stream = output.add_stream('libx264', rate=10)
                stream.width, stream.height, stream.pix_fmt = 320, 180, 'yuv420p'
                for number in range(3):
                    frame = av.VideoFrame(320, 180, 'yuv420p')
                    for plane in frame.planes:
                        plane.update(bytes([100 + number]) * plane.buffer_size)
                    for packet in stream.encode(frame): output.mux(packet)
                for packet in stream.encode(): output.mux(packet)
            actual_open = av.open
            options = []
            def local_source(url, **kwargs):
                options.append(kwargs['options'])
                return actual_open(filename)
            decoder = BedsideDecoder('rtsp://carepad:Test1234Test5678@192.168.1.46:8554/live')
            decoder.ready.connect(lambda _: decoder.cancel.set())
            with patch('bedside_monitor.video.av.open', side_effect=local_source):
                decoder.run()
            image = decoder.take_frame()
            self.assertIsNotNone(image)
            self.assertEqual((image.width(), image.height()), (320, 180))
            self.assertEqual(options[0]['rtsp_transport'], 'tcp')
            self.assertEqual(options[0]['allowed_media_types'], 'video')
            self.assertEqual(decoder._url, '')


if __name__ == '__main__':
    unittest.main()

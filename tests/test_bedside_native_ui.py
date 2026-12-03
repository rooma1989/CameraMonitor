"""The light bedside workspace stays legible under the OS dark palette."""
import unittest,tempfile
from PySide6.QtGui import QPalette,QColor
from PySide6.QtWidgets import QApplication
from test_bedside_ui import build_preview,APP

class NativePaletteContracts(unittest.TestCase):
 def test_dark_system_palette_does_not_hide_workspace_text(self):
  original=APP.palette();dark=QPalette(original)
  for role in (QPalette.ColorRole.WindowText,QPalette.ColorRole.Text,QPalette.ColorRole.ButtonText):dark.setColor(role,QColor('#ffffff'))
  dark.setColor(QPalette.ColorRole.Window,QColor('#303030'));APP.setPalette(dark)
  try:
   with tempfile.TemporaryDirectory() as folder:
    w,c=build_preview(folder);w.show();APP.processEvents()
    try:
     for widget in (w.summary,w.auto,w.search,w.alarm_list):
      self.assertLess(widget.palette().color(widget.foregroundRole()).lightness(),180)
     self.assertEqual(w.wall.palette().color(QPalette.ColorRole.Window).name(),'#f1f5f9')
    finally:
     for t in w.tiles.values():t.active_url='';t.stop_decoder()
     APP.processEvents();w.close_allowed=True;w.close();w.deleteLater();APP.processEvents()
  finally:APP.setPalette(original)

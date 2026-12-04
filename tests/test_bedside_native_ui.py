"""Both approved bedside themes remain legible under the OS dark palette."""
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
     def luminance(color):
      values=[x/12.92 if x<=.04045 else ((x+.055)/1.055)**2.4 for x in color.getRgbF()[:3]]
      return sum(a*b for a,b in zip(values,(.2126,.7152,.0722)))
     for theme,ground in (('dark','#0b0f14'),('light','#eef2f6')):
      w.apply_theme(theme);APP.processEvents()
      for widget,background in ((w.summary,w.summary.parentWidget()),(w.settings_menu,w.settings_menu),(w.search,w.search),(w.alarm_list,w.alarm_list)):
       fg=luminance(widget.palette().color(widget.foregroundRole()))
       bg=luminance(background.palette().color(background.backgroundRole()))
       self.assertGreaterEqual((max(fg,bg)+.05)/(min(fg,bg)+.05),4.5,(theme,widget))
      self.assertEqual(w.wall.palette().color(QPalette.ColorRole.Window).name(),ground)
    finally:
     for t in w.tiles.values():t.active_url='';t.stop_decoder()
     APP.processEvents();w.close_allowed=True;w.close();w.deleteLater();APP.processEvents()
  finally:APP.setPalette(original)

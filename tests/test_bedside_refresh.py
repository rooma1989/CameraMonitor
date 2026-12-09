"""User-visible regressions: usable canvas, readable popup and explicit code switch."""
import tempfile
import unittest
from unittest.mock import patch
from PySide6.QtGui import QPalette, QColor
from PySide6.QtWidgets import QMessageBox, QDialog
from test_bedside_audit_fixes import UiFixture, APP
from test_bedside_monitor import claim

class WorkspaceRefreshTests(UiFixture):
    def test_single_bed_uses_canvas_after_multiple_beds_and_resize(self):
        self.login_and_play()
        self.c._claims([claim(), claim(id=8, claim_id=8, bed_id=11)])
        self.c._claims([claim(id=8, claim_id=8, bed_id=11, status=0, grant_state='released')])
        for width, height in ((1440,900),(1024,768)):
            self.window.resize(width,height);APP.processEvents()
            tile=self.window.tiles[7];area=self.window.scroll.viewport()
            self.assertGreater(tile.width(),area.width()*.9)
            self.assertGreater(tile.height(),area.height()*.9)
            self.assertGreater(tile.surface.height(),area.height()*.65)

    def test_dropdown_popup_is_readable_with_dark_system_palette(self):
        old=APP.palette();dark=QPalette(old)
        dark.setColor(QPalette.ColorRole.Base,QColor('#202027'))
        dark.setColor(QPalette.ColorRole.Text,QColor('#eeeeee'))
        APP.setPalette(dark)
        try:
            self.login_and_play();menu=self.window.columns.menu();menu.setPalette(dark)
            menu.popup(self.window.columns.mapToGlobal(self.window.columns.rect().bottomLeft()));APP.processEvents()
            image=menu.grab().toImage();row=menu.actionGeometry(menu.actions()[2])
            self.assertGreater(image.pixelColor(image.width()-6,row.center().y()).lightness(),200)
            self.assertTrue(any(image.pixelColor(x,y).lightness()<100 for y in range(row.top()+2,row.bottom()-2) for x in range(8,row.width()-8)), 'option text must be visible')
            menu.actions()[1].trigger();self.assertEqual(self.window.columns.currentText(),'1')
            menu.close()
        finally:APP.setPalette(old)

    def test_change_code_releases_and_clears_saved_login_without_restoring_old_code(self):
        self.login_and_play();self.assertIsNotNone(self.base.store.load_session())
        self.assertIsNotNone(getattr(self.window,'change_code',None),'a visible code-switch action is required')
        self.assertEqual(self.window.change_code.text(),'更换授权码')
        with patch('bedside_monitor.app.QMessageBox.question',return_value=QMessageBox.StandardButton.Yes):
            self.window.change_code.click()
        self.assertFalse(self.c.logged_in)
        self.base.complete('logout',{})
        self.assertIsNone(self.base.store.load_session())
        self.assertEqual(self.window.pages.currentIndex(),0)
        self.assertEqual(self.window.institution.text(),'护理工作站')
        self.assertFalse(self.c.auth_code)
        self.c.restore();self.assertIsNone(self.base.tag('login'))
        self.c.login('different-code');self.assertEqual(self.c.auth_code,'different-code')

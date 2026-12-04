"""Independent executable entry point; never launches CameraMonitor's old UI."""
from multiprocessing import freeze_support
from bedside_monitor.app import main


class NoStartup:
    """The build check never modifies the user's login items."""
    last_error = ''

    def enable(self):
        return True

    def disable(self):
        return True

    def is_enabled(self):
        return False


def smoke_window(folder):
    from pathlib import Path
    from PySide6.QtCore import QSettings
    from PySide6.QtGui import QIcon
    import bedside_monitor.app as client_app
    from bedside_monitor.api import BedsideClient
    from bedside_monitor.sync import Controller

    settings = QSettings(str(Path(folder) / 'workstation.ini'), QSettings.Format.IniFormat)
    # Never restore a session or contact an institution during the build check.
    controller = Controller(BedsideClient('http://127.0.0.1:1'), settings)
    window = client_app.BedsideWindow(controller, settings, autostart=NoStartup())
    icon = Path(client_app.__file__).resolve().parent / 'assets/bedside-icon-v2.png'
    window.setWindowIcon(QIcon(str(icon)))
    return window


def smoke_test(result_path):
    import sys
    import tempfile
    import uuid
    from pathlib import Path
    import av
    from PySide6.QtCore import QTimer
    from PySide6.QtNetwork import QSslSocket
    from PySide6.QtWebSockets import QWebSocket
    from PySide6.QtWidgets import QApplication
    from bedside_monitor.state import SessionStore

    assert av.Codec('h264', 'r').is_decoder
    assert av.Codec('pcm_s16be', 'r').is_decoder
    app = QApplication.instance() or QApplication([])
    assert QSslSocket.supportsSsl(), 'TLS backend missing from the bundle'
    assert QWebSocket() is not None
    vault = SessionStore().vault()
    assert vault.priority > 0, 'Native credential backend missing'
    if sys.platform == 'win32':
        service = 'BedsideMonitor.packaging-smoke.' + uuid.uuid4().hex
        secret = uuid.uuid4().hex
        try:
            vault.set_password(service, 'probe', secret)
            assert vault.get_password(service, 'probe') == secret
        finally:
            if vault.get_password(service, 'probe') is not None:
                vault.delete_password(service, 'probe')
        assert vault.get_password(service, 'probe') is None
    app.setQuitOnLastWindowClosed(False)
    with tempfile.TemporaryDirectory(prefix='bedside-smoke-', ignore_cleanup_errors=True) as folder:
        window = smoke_window(folder)
        assert not window.windowIcon().isNull(), 'Bundled application icon missing'
        window.shutdown_complete.connect(app.quit)
        window.show()
        QTimer.singleShot(1000, window.begin_quit)
        QTimer.singleShot(10000, app.quit)
        assert app.exec() == 0 and window.close_allowed and window.controller.workers_closed
    Path(result_path).write_text('ok', encoding='utf-8')


if __name__ == '__main__':
    freeze_support()
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == '--packaging-smoke-test':
        smoke_test(sys.argv[2])
    else:
        raise SystemExit(main())

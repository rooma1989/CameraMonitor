"""独立启动项，绝不覆盖 CameraMonitor 的已有启动设置。"""
import plistlib
from camera_monitor.autostart import AutoStart, FROM_SOURCE, TEMPORARY_LOCATION, WRITE_FAILED, UNSUPPORTED, RUN_KEY, APPROVED_KEY

NAME = 'BedsideMonitor'
LABEL = 'com.bedsidemonitor.desktop'


class BedsideAutoStart(AutoStart):
    @property
    def plist_path(self):
        return self.launch_agents / f'{LABEL}.plist'

    def _enable(self):
        if not self.frozen:
            return FROM_SOURCE
        try:
            if self.platform == 'win32':
                reg = self._winreg()
                with reg.CreateKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
                    reg.SetValueEx(key, NAME, 0, reg.REG_SZ, self.command())
                try:
                    with reg.OpenKey(reg.HKEY_CURRENT_USER, APPROVED_KEY, 0, reg.KEY_SET_VALUE) as key:
                        reg.DeleteValue(key, NAME)
                except FileNotFoundError:
                    pass
                return ''
            if self.platform == 'darwin':
                if self._is_temporary_mac_location():
                    return TEMPORARY_LOCATION
                self.launch_agents.mkdir(parents=True, exist_ok=True)
                with open(self.plist_path, 'wb') as output:
                    plistlib.dump(dict(Label=LABEL, ProgramArguments=[self.executable, '--autostart'], RunAtLoad=True), output)
                return ''
        except OSError:
            return WRITE_FAILED
        return UNSUPPORTED

    def disable(self):
        if not self.frozen:
            return False
        try:
            if self.platform == 'win32':
                reg = self._winreg()
                with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_SET_VALUE) as key:
                    reg.DeleteValue(key, NAME)
            elif self.platform == 'darwin':
                self.plist_path.unlink(missing_ok=True)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def _disabled_in_task_manager(self, reg):
        try:
            with reg.OpenKey(reg.HKEY_CURRENT_USER, APPROVED_KEY, 0, reg.KEY_READ) as key:
                value, _ = reg.QueryValueEx(key, NAME)
                return isinstance(value, bytes) and bool(value[0] & 1)
        except (OSError, IndexError):
            return False

    def is_enabled(self):
        if self.platform != 'win32':
            return super().is_enabled()
        try:
            reg = self._winreg()
            with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY, 0, reg.KEY_READ) as key:
                value, _ = reg.QueryValueEx(key, NAME)
            return value == self.command() and not self._disabled_in_task_manager(reg)
        except OSError:
            return False

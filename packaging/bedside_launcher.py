"""Independent executable entry point; never launches CameraMonitor's old UI."""
from bedside_monitor.app import main

if __name__ == '__main__':
    raise SystemExit(main())

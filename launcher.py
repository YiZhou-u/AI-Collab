import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

URL = 'http://127.0.0.1:8765/'


def ready():
    try:
        with urllib.request.urlopen(URL + 'api/events?after=0', timeout=2) as response:
            return response.status == 200
    except OSError:
        return False


if not ready():
    flags = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0)
    subprocess.Popen([sys.executable, str(Path(__file__).with_name('live.py'))],
                     cwd=Path(__file__).parent, creationflags=flags)
    for _ in range(30):
        if ready():
            break
        time.sleep(0.5)
    else:
        raise SystemExit('页面服务启动失败，请查看服务窗口中的错误信息。')

webbrowser.open(URL)

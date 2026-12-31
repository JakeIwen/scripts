"""Fixed local identities; never resolve the venv interpreter symlink."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOME = Path.home()
DIRECTORY = ROOT / 'macbook/mac_panel'
LABEL = 'com.jacobr.mac-panel'
DEFAULT_PORT = 8769


def port_from_env(environ):
    """MAC_PANEL_PORT lets a worktree run a second instance; anything but plain digits keeps the default."""
    value = environ.get('MAC_PANEL_PORT', '')
    return int(value) if value.isascii() and value.isdecimal() and 0 < int(value) < 65536 else DEFAULT_PORT


def data_dir(port):
    """Runtime files (ownership record, scratch): another port must not overwrite the installed panel's."""
    installed = ROOT / 'tmp/mac-panel'
    return installed if port == DEFAULT_PORT else installed / f'port-{port}'


def history_dir(port):
    """Default history folder, unless MAC_PANEL_STATE_DIR names one; a dev instance keeps its own."""
    return HOME / '.local/state/mac-panel' if port == DEFAULT_PORT else data_dir(port)


# The LaunchAgent plist never sets the override, so the installed panel always serves DEFAULT_PORT.
PORT = port_from_env(os.environ)
DATA = data_dir(PORT)
RECORD = DATA / 'ownership.json'
HISTORY_DIR = history_dir(PORT)
HOST = f'127.0.0.1:{PORT}'
# The controller manages the installed panel only, so it uses these and never the names that follow the override.
INSTALLED_DATA = data_dir(DEFAULT_PORT)
INSTALLED_RECORD = INSTALLED_DATA / 'ownership.json'
INSTALLED_HOST = f'127.0.0.1:{DEFAULT_PORT}'
INSTALLED_URL = f'http://{INSTALLED_HOST}'
CHILD_PATH = '/usr/bin:/bin:/usr/sbin:/sbin'
PYTHON = HOME / '.local/share/mac-panel/venv/bin/python'
PLIST = HOME / 'Library/LaunchAgents' / f'{LABEL}.plist'
PREPARED = INSTALLED_DATA / f'{LABEL}.plist'
LOG = INSTALLED_DATA / 'panel.log'
DEFERRED = ('/bin/zsh', str(ROOT / 'macbook/scripts/deferred.zsh'))
RESTORE = ('/usr/bin/python3', '-I', '-B', str(ROOT / 'shared/sh/llm_restore.py'))
# Where the CLI keeps saved sets (the panel's child environment never sets LLM_RESTORE_STATE, so this is fixed).
RESTORE_SAVED = HOME / '.local/state/llm-restore/saved'
GUARD = ('/usr/bin/python3', '-B', str(ROOT / 'macbook/bettertouchtool/btt.py'), 'guard')
# Not -I: the script finds its log_rotate package beside itself on sys.path, and -I drops that.
LOG_ROTATE = ('/usr/bin/python3', '-B', str(ROOT / 'macbook/scripts/log_rotate.py'))
# What the LaunchAgent plist sets; passed explicitly so a panel started without it still works.
LOG_ROTATE_ENV = {'PYTHONPATH': str(ROOT / 'shared/python')}
LOG_ROTATE_LABEL = 'com.jacobr.log-rotate'

"""Read and change the live Aqua appearance without overwriting an Auto schedule."""
import subprocess
from enum import Enum


class Appearance(str, Enum):
    DARK = 'dark'
    LIGHT = 'light'
    AUTO = 'auto'


class AppearanceError(RuntimeError):
    pass


class AutomationDenied(AppearanceError):
    pass


# Recheck Auto inside each setter, including rollback. System Events exposes
# the effective Boolean, not whether it belongs to a system-managed schedule.
SCRIPT = '''
ObjC.import('Foundation');
function run(argv) {
    if ($.NSUserDefaults.standardUserDefaults.boolForKey('AppleInterfaceStyleSwitchesAutomatically'))
        return 'auto';
    const prefs = Application('System Events').appearancePreferences;
    if (argv.length && prefs.darkMode() !== (argv[0] === 'dark'))
        prefs.darkMode = argv[0] === 'dark';
    return prefs.darkMode() ? 'dark' : 'light';
}
'''


def appearance(target: Appearance | None = None) -> Appearance:
    argv = ['/usr/bin/osascript', '-l', 'JavaScript', '-e', SCRIPT]
    if target is not None:
        argv.append(target.value)
    try:
        result = subprocess.run(argv, text=True, capture_output=True, timeout=6)
    except subprocess.TimeoutExpired:
        raise AppearanceError('System Events timed out. Approve any Automation prompt, then retry.') from None
    except OSError:
        raise AppearanceError('Could not start System Events.') from None
    if result.returncode:
        if '-1743' in result.stderr or 'not authorized' in result.stderr.lower():
            raise AutomationDenied('Allow Automation of System Events in Privacy & Security, then retry.')
        raise AppearanceError('System Events could not access the Mac appearance.')
    try:
        actual = Appearance(result.stdout.strip())
    except ValueError:
        raise AppearanceError('Unexpected appearance from System Events.') from None
    if actual == Appearance.AUTO and target == Appearance.LIGHT:
        raise AppearanceError('Mac appearance is set to Auto. Choose Light or Dark first.')
    if target is not None and actual not in (target, Appearance.AUTO):
        raise AppearanceError('The Mac did not switch appearance.')
    return actual

"""Stable trigger identities shared by the installers that need a same-key exemption."""
import uuid

NAMESPACE = uuid.UUID('5d0f6a3e-2b8c-4f71-9e2a-7c4b1d9e6f30')
FINDER_PASTE_ID = 'EDA649C3-026B-4402-9BF9-CE339233EFB2'
PASTE_LINE_ID = str(uuid.uuid5(NAMESPACE, 'paste line')).upper()
VANTV_KEY_ID = '43F18399-FEE7-4BFD-A41B-D85C9C36D68E'
DICTATION_KEY_ID = str(uuid.uuid5(NAMESPACE, 'dictation key')).upper()
BRAVE_BUNDLE = 'com.brave.Browser'
# Where each F16 trigger may fire. Both installers build their condition from these, and
# refuse to enable beside a peer whose installed condition differs (see trigger_install.peer_scope_errors).
VANTV_SCOPE_CONDITION = f'BTTActiveAppBundleIdentifier == "{BRAVE_BUNDLE}"'
DICTATION_SCOPE_CONDITION = f'BTTActiveAppBundleIdentifier != "{BRAVE_BUNDLE}"'
PEER_SCOPE_CONDITIONS = {VANTV_KEY_ID: VANTV_SCOPE_CONDITION, DICTATION_KEY_ID: DICTATION_SCOPE_CONDITION}
# Each pair is disjoint by condition: Finder file focus vs writable text focus (Cmd-V),
# Brave frontmost vs any other app (F16). No other pair is exempt.
DISJOINT_TRIGGER_PAIRS = (frozenset({FINDER_PASTE_ID, PASTE_LINE_ID}),
                          frozenset({VANTV_KEY_ID, DICTATION_KEY_ID}))

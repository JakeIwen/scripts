"""Lazy CoreGraphics display adapter, with EDID serials from IOKit."""
import plistlib
import subprocess

from .model import DisplayInfo, EdidIdentity, MIRROR_NAME, with_edid_serials

IOREG = "/usr/sbin/ioreg"
# Apple Silicon framebuffers; a port with no display attached has no DisplayAttributes.
FRAMEBUFFER_CLASS = "IOMobileFramebufferShim"
IOREG_TIMEOUT_SECONDS = 5.0


def edid_identities() -> list[EdidIdentity]:
    output = subprocess.run(
        [IOREG, "-a", "-r", "-d", "1", "-c", FRAMEBUFFER_CLASS],
        check=True, capture_output=True, timeout=IOREG_TIMEOUT_SECONDS,
    ).stdout
    entries = plistlib.loads(output) if output.strip() else []
    identities = []
    for entry in entries:
        product = (entry.get("DisplayAttributes") or {}).get("ProductAttributes") or {}
        if "LegacyManufacturerID" in product and "ProductID" in product:
            identities.append((int(product["LegacyManufacturerID"]), int(product["ProductID"]),
                               str(product.get("AlphanumericSerialNumber", ""))))
    return identities


def online_displays() -> list[DisplayInfo]:
    import Quartz
    from AppKit import NSApplication, NSApplicationActivationPolicyProhibited, NSScreen

    # Homebrew's framework Python runs inside Python.app, so touching AppKit
    # registers the agent as a regular app with a Dock icon and no windows.
    NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyProhibited)
    error, display_ids, _count = Quartz.CGGetOnlineDisplayList(16, None, None)
    if error != 0:
        raise RuntimeError(f"CGGetOnlineDisplayList failed with error {error}")
    names = {
        int(screen.deviceDescription()["NSScreenNumber"]): str(screen.localizedName())
        for screen in NSScreen.screens()
    }
    return with_edid_serials([
        DisplayInfo(
            int(display_id),
            names.get(int(display_id))
            or (MIRROR_NAME if Quartz.CGDisplayIsInMirrorSet(display_id) else "unnamed"),
            bool(Quartz.CGDisplayIsBuiltin(display_id)),
            int(Quartz.CGDisplayVendorNumber(display_id)),
            int(Quartz.CGDisplayModelNumber(display_id)),
            int(Quartz.CGDisplayUnitNumber(display_id)),
            int(Quartz.CGDisplaySerialNumber(display_id)),
        )
        for display_id in display_ids
    ], edid_identities())

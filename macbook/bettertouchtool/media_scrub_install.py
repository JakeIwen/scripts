"""Plan and guarded transaction for the Media track-scrub slider (install_media_scrub.py).

One transaction makes PPause icon-only and adds or updates the playback status
Web View with its slider. Every field it may write is recorded before the
write as an Edit (old value, intended value). A failure restores each field only while it
still holds the intended value, so a concurrent edit is kept and reported rather than
overwritten; anything unrestored is reported as ROLLBACK INCOMPLETE.

Works through BTT's socket CLI (`call(command, **parameters)`, btt_socket.call), which
tests replace with an in-memory fake; writes too big for the socket go over Apple Events
(btt_apple_events.routed, whose `large` writer tests replace the same way). Python 3.9+, stdlib only.
"""
from __future__ import annotations

import copy
import json
import time
from typing import Any, Callable, Dict, List, Optional
import uuid

from btt_apple_events import routed
from btt_common import MEDIA
from media_submenu import ITEM

PPAUSE = "BDFEAEF1-6961-4B05-9A62-E70C54332C4C"
NAMESPACE = uuid.UUID("8E2A6B1C-3D4F-4A57-9C80-1B7E5D2F6A93")
SCRUB = str(uuid.uuid5(NAMESPACE, "media-scrub-slider")).upper()
IDENTIFIER = "media-scrub"
BUTTON_WIDTH, WIDTH, HEIGHT = 60, 300, 40
MIN_WIDTH, MAX_WIDTH = "BTTMenuItemMinWidth", "BTTMenuItemMaxWidth"
ITEM_TYPES = {PPAUSE: 773, SCRUB: 778}
UPDATE_INTERVAL = 1
# Fields BTT leaves out of an export while they hold their default.
DEFAULTS = {"BTTMenuItemKeepActiveInBackground": 0}
VOLATILE = {"BTTLastUpdatedAt", "BTTLastChangeUUID", "BTTFloatingMenuRenderedPreview"}
ABSENT = {"__absent__": True}
SAVED_WAIT_SECONDS = 45

Call = Callable[..., str]
Edit = Dict[str, Any]


class Refusal(RuntimeError):
    """The menu differs from the inspected shape; nothing was written."""


class InstallFailed(RuntimeError):
    def __init__(self, message: str, incomplete: bool, backup: Any):
        super().__init__(message)
        self.incomplete, self.backup = incomplete, backup


def canon(value: Any) -> Any:
    """A comparison form: flags and integral floats are plain numbers, volatile keys are gone."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: canon(item) for key, item in value.items() if key not in VOLATILE}
    if isinstance(value, list):
        items = [canon(item) for item in value]
        if items and all(isinstance(item, dict) and "BTTUUID" in item for item in items):
            items.sort(key=lambda item: item["BTTUUID"])
        return items
    return value


def same(left: Any, right: Any) -> bool:
    return canon(left) == canon(right)


def read_trigger(call: Call, uid: str) -> Any:
    value = json.loads(call("get_trigger", uuid=uid) or "{}")
    hits = [item for item in (value if isinstance(value, list) else [value])
            if isinstance(item, dict) and item.get("BTTUUID") == uid]
    if len(hits) > 1:
        raise Refusal("BTT exported more than one trigger %s; no changes made." % uid)
    return hits[0] if hits else None


def scrub_config(page: str) -> Dict[str, Any]:
    # BTTMenuItemWebViewPlain 0 keeps BTT's script bridge (runShellScript) in the page, and
    # KeepActiveInBackground 0 lets BTT suspend the page when the bar closes.
    return {"BTTMenuElementIdentifier": IDENTIFIER, "BTTMenuItemText": page,
            "BTTMenuItemWebViewPlain": 0, "BTTMenuItemKeepActiveInBackground": 0,
            MIN_WIDTH: WIDTH, MAX_WIDTH: WIDTH,
            "BTTMenuItemMinHeight": HEIGHT, "BTTMenuItemMaxHeight": HEIGHT,
            "BTTMenuItemBackgroundType": 4, "BTTMenuAlwaysUseLightMode": 1,
            "BTTMenuItemVisibleWhileActive": 1, "BTTMenuItemVisibleWhileInactive": 1}


def scrub_item(config: Dict[str, Any], order: int) -> Dict[str, Any]:
    return dict(ITEM, BTTUUID=SCRUB, BTTTriggerType=ITEM_TYPES[SCRUB], BTTTriggerParentUUID=MEDIA,
                BTTOrder=order, BTTMenuName=IDENTIFIER, BTTMenuConfig=config)


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def enabled_patch(node: Dict[str, Any]) -> Dict[str, Any]:
    """The node's exported enabled flags. BTT defaults an omitted flag to 1 even on a
    field-only update_trigger, so every such patch carries them (repair_script_paths.js's
    pathEnabledPatch, which is JXA and cannot be imported here)."""
    return {key: node[key] for key in ("BTTEnabled", "BTTEnabled2") if key in node}


def order_patch(call: Call, uid: str, order: int) -> str:
    node = read_trigger(call, uid)
    if node is None:
        raise RuntimeError("%s disappeared" % uid)
    return json.dumps(dict(enabled_patch(node), BTTOrder=order))


def _enabled(node: Dict[str, Any]) -> bool:
    return all(int(node.get(key, 1)) == 1 for key in ("BTTEnabled", "BTTEnabled2"))


def _order(node: Dict[str, Any]) -> int:
    value = node.get("BTTOrder")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise Refusal("Media item %s has a missing or fractional order; no changes made." % node.get("BTTUUID"))
    return int(value)


def config_value(node: Dict[str, Any], key: str) -> Any:
    config = node.get("BTTMenuConfig") or {}
    return config[key] if key in config else DEFAULTS.get(key, ABSENT)


def _config_edits(node: Dict[str, Any], uid: str, wanted: Dict[str, Any]) -> List[Edit]:
    edits = []
    for key, value in wanted.items():
        old = config_value(node, key)
        # update_menu_item can restore a value but cannot remove a newly added key.
        invalid_width = key in (MIN_WIDTH, MAX_WIDTH) and (isinstance(old, bool) or not isinstance(old, (int, float)))
        if old is None or old == ABSENT or invalid_width:
            raise Refusal(f"{uid} lacks a reversible prior value for {key}; no changes made.")
        if not same(old, value):
            edits.append(dict(uuid=uid, scope="config", key=key, old=old, new=value))
    return edits


def _check_media(media: Any) -> None:
    config = (media or {}).get("BTTMenuConfig") or {}
    if (not media or media.get("BTTUUID") != MEDIA or _int(media.get("BTTTriggerType")) != 767
            or not _enabled(media) or not isinstance(media.get("BTTMenuItems"), list)
            or config.get("BTTMenuElementIdentifier") != "Media"):
        raise Refusal("Cannot read the complete enabled Media menu; no changes made.")


def _known_play_script(script: Any, play_source: str) -> bool:
    if not isinstance(script, str) or not play_source.strip():
        return False
    if script.strip() == play_source.strip():
        return True
    # Both shipped polling scripts used this failure marker. A comment mentioning
    # a former command in an unrelated script is not permission to replace it.
    if "__BTT_PLAY_STATUS_UNAVAILABLE__" not in script or "runShellScript(" not in script:
        return False
    return ("ssh " in script and "play_status" in script) or ("media_scrub.py" in script and "status --text" in script)


def _ppause_config(ppause: Dict[str, Any], play_source: str) -> Dict[str, Any]:
    settings = (ppause.get("BTTMenuConfig") or {}).get("BTTMenuScriptSettings") or {}
    if (_int(ppause.get("BTTTriggerType")) != ITEM_TYPES[PPAUSE] or not _enabled(ppause)
            or config_value(ppause, "BTTMenuElementIdentifier") != "PPause"
            or config_value(ppause, "BTTMenuItemScriptActive") != 1
            or any(config_value(ppause, key) != HEIGHT for key in ("BTTMenuItemMinHeight", "BTTMenuItemMaxHeight"))
            or not isinstance(settings, dict) or _int(settings.get("BTTScriptType")) != 3
            or not _known_play_script(settings.get("BTTAppleScriptString"), play_source)):
        raise Refusal("PPause differs from the inspected shape; no changes made.")
    return {"BTTMenuScriptSettings": dict(settings, BTTAppleScriptString=play_source,
                                           BTTScriptFunctionToCall="itemScript"),
            "BTTMenuScriptUpdateInterval": UPDATE_INTERVAL, "BTTMenuItemScriptActive": 1,
            MIN_WIDTH: BUTTON_WIDTH, MAX_WIDTH: BUTTON_WIDTH,
            "BTTMenuItemMinHeight": HEIGHT, "BTTMenuItemMaxHeight": HEIGHT}


def make_plan(media: Any, scrub: Any, play_source: str, page: str) -> Dict[str, Any]:
    """Every intended change, read-only. Raises Refusal when Media or PPause differ from the known shape."""
    _check_media(media)
    children = media["BTTMenuItems"]
    old_orders = {child["BTTUUID"]: _order(child) for child in children}
    hits = [child for child in children if child["BTTUUID"] == PPAUSE]
    if len(hits) != 1 or len(old_orders) != len(children):
        raise Refusal("PPause is missing, duplicated or the menu has duplicate UUIDs; no changes made.")
    ppause = hits[0]
    expected = {PPAUSE: _ppause_config(ppause, play_source), SCRUB: scrub_config(page)}
    edits = _config_edits(ppause, PPAUSE, expected[PPAUSE])
    existing = next((child for child in children if child["BTTUUID"] == SCRUB), None)
    shifts: Dict[str, tuple] = {}
    if existing is not None:
        if (_int(existing.get("BTTTriggerType")) != ITEM_TYPES[SCRUB] or not _enabled(existing)
                or config_value(existing, "BTTMenuElementIdentifier") != IDENTIFIER):
            raise Refusal("The slider item is disabled, retyped or renamed; no changes made.")
        # An installed item keeps its position, so a hand reorder survives.
        order = old_orders[SCRUB]
        edits += _config_edits(existing, SCRUB, expected[SCRUB])
    else:
        order = old_orders[PPAUSE] + 1
        shifts = {uid: (old, old + 1) for uid, old in old_orders.items() if old > old_orders[PPAUSE]}
        edits += [dict(uuid=uid, scope="order", key="BTTOrder", old=old, new=new)
                  for uid, (old, new) in shifts.items()]
    final = {uid: shifts[uid][1] if uid in shifts else old for uid, old in old_orders.items()}
    final[SCRUB] = order
    names = {child["BTTUUID"]: child.get("BTTMenuName") or "" for child in children}
    touched = {edit["uuid"] for edit in edits}
    if existing is None:
        touched.add(SCRUB)
    plan = {"media_before": media, "expected": expected, "exists": existing is not None,
            "edits": edits, "order": order, "final_orders": final, "names": names,
            "touched": sorted(touched)}
    _check_scrub_copy(scrub, plan)
    return plan


def is_noop(plan: Dict[str, Any]) -> bool:
    return plan["exists"] and not plan["edits"]


def describe(plan: Dict[str, Any]) -> List[str]:
    lines = []
    ppause = [e for e in plan["edits"] if e["uuid"] == PPAUSE]
    lines.append("PPause (%s): %s" % (PPAUSE, "; ".join(
        "%s -> %s" % (e["key"], "icon only (no poll)" if e["key"] == "BTTMenuScriptSettings"
                      else e["new"]) for e in ppause) or "already configured"))
    if plan["exists"]:
        keys = [e["key"] for e in plan["edits"] if e["uuid"] == SCRUB]
        lines.append("Playback status and slider (%s): %dx%d in place (%s), order stays %d" % (
            SCRUB, WIDTH, HEIGHT, ", ".join(keys) or "already configured", plan["order"]))
    else:
        lines.append("Playback status and slider (%s): add Web View (type 778) %dx%d after PPause at order %d"
                     % (SCRUB, WIDTH, HEIGHT, plan["order"]))
    shifts = [e for e in plan["edits"] if e["scope"] == "order"]
    for edit in shifts:
        lines.append("  order %s: %s %d -> %d" % (edit["uuid"], plan["names"][edit["uuid"]] or "(unnamed)",
                                                  edit["old"], edit["new"]))
    if not shifts:
        lines.append("  no sibling orders change")
    return lines


# --- apply -----------------------------------------------------------------------------


def _strip(media: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    """Compare everything outside the exact patches, including native actions and icons."""
    result = copy.deepcopy(media)
    if not plan["exists"]:
        result["BTTMenuItems"] = [c for c in result["BTTMenuItems"] if c["BTTUUID"] != SCRUB]
    children = {child["BTTUUID"]: child for child in result["BTTMenuItems"]}
    for edit in plan["edits"]:
        child = children.get(edit["uuid"], {})
        fields = child.get("BTTMenuConfig", {}) if edit["scope"] == "config" else child
        fields.pop(edit["key"], None)
    return result


def _write(call: Call, edits: List[Edit], value_key: str) -> None:
    """Write one value_key ('new' or 'old') of each edit; config edits of one item go in one call."""
    patches: Dict[str, Dict[str, Any]] = {}
    for edit in edits:
        if edit["scope"] == "config":
            patches.setdefault(edit["uuid"], {})[edit["key"]] = edit[value_key]
        else:
            call("update_trigger", uuid=edit["uuid"], json=order_patch(call, edit["uuid"], edit[value_key]))
    for uid, patch in patches.items():
        call("update_menu_item", uuid=uid, json=json.dumps(patch), persist="true")


def _value(call: Call, edit: Edit) -> Any:
    node = read_trigger(call, edit["uuid"])
    if node is None:
        raise RuntimeError("%s disappeared" % edit["uuid"])
    return node.get("BTTOrder") if edit["scope"] == "order" else config_value(node, edit["key"])


def _differences(config: Dict[str, Any], expected: Dict[str, Any]) -> List[str]:
    return [key for key, value in expected.items()
            if not same(config.get(key, DEFAULTS.get(key, ABSENT)), value)]


def verify(call: Call, plan: Dict[str, Any]) -> Dict[str, Any]:
    media = read_trigger(call, MEDIA)
    _check_media(media)
    errors = []
    children = {child["BTTUUID"]: child for child in media["BTTMenuItems"]}
    actual = {uid: child.get("BTTOrder") for uid, child in children.items()}
    if len(children) != len(media["BTTMenuItems"]) or not same(actual, plan["final_orders"]):
        errors.append("sibling orders differ from the plan")
    for uid, expected in plan["expected"].items():
        item = children.get(uid)
        name = "PPause" if uid == PPAUSE else "slider"
        if item is None or _int(item.get("BTTTriggerType")) != ITEM_TYPES[uid] or not _enabled(item):
            errors.append(f"{name} missing, disabled or retyped")
        else:
            errors += [f"{name} {key}" for key in _differences(item.get("BTTMenuConfig") or {}, expected)]
    if not same(_strip(media, plan), _strip(plan["media_before"], plan)):
        errors.append("unexpected change outside the planned edits")
    if errors:
        raise RuntimeError("Readback failed: " + "; ".join(errors))
    return media


def saved_errors(saved: Dict[str, Dict[str, Any]], plan: Dict[str, Any]) -> List[str]:
    """Disk state after BTT's asynchronous save, from btt_common.records()."""
    errors = []
    for uid, order in plan["final_orders"].items():
        record = saved.get(uid)
        if record is None:
            errors.append(uid + ": not saved")
        elif record["parent"] != MEDIA or record["ZORDER"] != order:
            errors.append(uid + ": saved parent/order differs")
    for uid, expected in plan["expected"].items():
        record = saved.get(uid)
        if record is None:
            continue
        if record["ZGESTURETYPE"] != ITEM_TYPES[uid] or record["ZENABLEDNEW"] == 0:
            errors.append(uid + ": saved type or enabled state differs")
        errors += [f"{uid}: saved {key} differs" for key in _differences(record["config"], expected)]
    return errors


def _check_scrub_copy(scrub: Any, plan: Dict[str, Any]) -> None:
    # Rollback reads the item by UUID. Its standalone export must agree with the
    # nested Media export for every slider field we may need to put back.
    if not plan["exists"]:
        if scrub is not None:
            raise Refusal("The slider's UUID exists outside the Media bar; no changes made.")
        return
    prior = {e["key"]: e["old"] for e in plan["edits"] if e["uuid"] == SCRUB}
    if (not isinstance(scrub, dict) or scrub.get("BTTUUID") != SCRUB
            or _differences(scrub.get("BTTMenuConfig") or {}, prior)):
        raise Refusal("Slider export disagrees with Media; no changes made.")


def reverse_plan(call: Call, forward: Dict[str, Any], backup_edits: List[Edit]) -> Dict[str, Any]:
    """Undo only an in-place update still matching the plan rebuilt from the private backup."""
    if not forward["exists"] or not forward["edits"] or not same(forward["edits"], backup_edits):
        raise Refusal("Backup does not match this in-place update; no changes made.")
    try:
        current = verify(call, forward)
    except RuntimeError as error:
        raise Refusal(f"Media changed after installation; no changes made. {error}") from error
    expected = copy.deepcopy(forward["expected"])
    edits = []
    for edit in forward["edits"]:
        expected[edit["uuid"]][edit["key"]] = edit["old"]
        edits.append(dict(edit, old=edit["new"], new=edit["old"]))
    return dict(forward, media_before=current, expected=expected, edits=edits)


def wait_saved(check: Callable[[], List[str]], sleep: Callable[[float], None] = time.sleep,
               monotonic: Callable[[], float] = time.monotonic, seconds: float = SAVED_WAIT_SECONDS) -> None:
    deadline = monotonic() + seconds
    while True:
        errors = check()
        if not errors:
            return
        if monotonic() >= deadline:
            raise RuntimeError("BTT has not saved the slider: " + "; ".join(errors))
        sleep(0.5)


def _restore(call: Call, edit: Edit, problems: List[str]) -> None:
    label = "%s %s" % (edit["uuid"], edit["key"])
    try:
        current = _value(call, edit)
        if same(current, edit["old"]):
            return
        if not same(current, edit["new"]):
            problems.append("%s was changed by someone else; left as it is" % label)
            return
        _write(call, [edit], "old")
        if not same(_value(call, edit), edit["old"]):
            problems.append("%s did not take its old value" % label)
    except Exception as error:  # every field gets its turn
        problems.append("%s: %s" % (label, error))


def _widens_bounds(edit: Edit) -> bool:
    # Rollback restores fields individually. Widen first so min never exceeds max
    # between the two writes, whichever direction the bar was resized.
    return ((edit["key"] == MIN_WIDTH and edit["old"] < edit["new"])
            or (edit["key"] == MAX_WIDTH and edit["old"] > edit["new"]))


def rollback(call: Call, plan: Dict[str, Any], edits: List[Edit], created: bool) -> List[str]:
    """Undo one attempt; returns the problems that remain (empty: every field is restored)."""
    problems: List[str] = []
    if created:
        try:
            # A failed add may or may not have created it; delete only what exists.
            if read_trigger(call, SCRUB) is not None:
                call("delete_trigger", uuid=SCRUB)
                if read_trigger(call, SCRUB) is not None:
                    problems.append("the new slider item is still present")
        except Exception as error:
            problems.append("deleting the new slider item: %s" % error)
    for edit in sorted(reversed(edits), key=_widens_bounds, reverse=True):
        _restore(call, edit, problems)
    try:
        # A later patch can invalidate a field that already passed its own check.
        if not same(read_trigger(call, MEDIA), plan["media_before"]):
            problems.append("Media still differs from its backup")
    except Exception as error:
        problems.append("final readback: %s" % error)
    return problems


def apply_plan(call: Call, plan: Dict[str, Any], *, backup: Callable[[Dict[str, Any]], Any],
               saved_check: Callable[[], List[str]],
               wait: Optional[Callable[[Callable[[], List[str]]], None]] = None,
               large: Optional[Callable[..., None]] = None) -> str:
    """Back up, write, verify and wait for the saved store; on any failure undo and raise InstallFailed.

    The slider item and page updates exceed the socket's message size, so every write, the
    rollback's included, goes through `routed`."""
    call = routed(call, large)
    before = plan["media_before"]
    if not same(read_trigger(call, MEDIA), before):
        raise Refusal("Media changed since it was inspected; no changes made.")
    scrub = read_trigger(call, SCRUB)
    _check_scrub_copy(scrub, plan)
    path = backup({"media": before, "scrub": scrub, "edits": plan["edits"]})
    if not same(read_trigger(call, MEDIA), before):
        raise Refusal("Media changed during backup; no changes made. Backup: %s" % path)
    attempted: List[Edit] = []
    created = False
    try:
        # Each edit is recorded before its write: a call that errors may still have applied.
        config = [e for e in plan["edits"] if e["scope"] == "config" and e["uuid"] == PPAUSE]
        attempted += config
        _write(call, config, "new")
        if not plan["exists"]:
            attempted += [e for e in plan["edits"] if e["scope"] == "order"]
            created = True
            item = scrub_item(plan["expected"][SCRUB], plan["order"])
            call("add_new_trigger", json=json.dumps(item), parent_uuid=MEDIA)
        else:
            mine = [e for e in plan["edits"] if e["uuid"] == SCRUB]
            attempted += mine
            _write(call, mine, "new")
        # BTT may or may not renumber siblings on insert: converge on the planned map either way,
        # but only for orders this plan moves. Any other difference is someone else's edit.
        current = read_trigger(call, MEDIA)
        _check_media(current)
        moved = {e["uuid"]: e for e in plan["edits"] if e["scope"] == "order"}
        for child in current["BTTMenuItems"]:
            uid, planned = child["BTTUUID"], plan["final_orders"].get(child["BTTUUID"])
            if planned is None:
                raise RuntimeError("an unexpected item %s appeared in Media" % uid)
            if same(child.get("BTTOrder"), planned):
                continue
            if not (uid == SCRUB and created) and not (uid in moved and same(child.get("BTTOrder"), moved[uid]["old"])):
                raise RuntimeError("the order of %s changed while installing" % uid)
            call("update_trigger", uuid=uid, json=json.dumps(dict(enabled_patch(child), BTTOrder=planned)))
        verify(call, plan)
        (wait or wait_saved)(saved_check)
    except Exception as error:
        problems = rollback(call, plan, attempted, created)
        if problems:
            raise InstallFailed("%s\nROLLBACK INCOMPLETE: %s\nBackup: %s" % (error, "; ".join(problems), path),
                                True, path) from error
        raise InstallFailed("%s\nEvery changed field was restored. Backup: %s" % (error, path), False, path) from error
    return "Verified slider and PPause. Backup: %s" % path

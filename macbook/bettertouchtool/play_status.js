// play_status.js keeps PPause's native icon and click action. The adjacent Web View
// displays playback status, so use the button's empty idle label without another poll.
async function itemScript(itemUUID) {
    return JSON.stringify({BTTMenuItemText: ''});
}

###############################################################################
# Camera Controller - Add-on updates requested from the phone
# SPDX-License-Identifier: GPL-3.0-or-later
###############################################################################
"""The phone can ask Blender to update this add-on; Blender does all the work.

* ``pong_fields`` tells the app, in every ``pong``, whether a newer version is known (from the
  GitHub check) so it can ask the user right after connecting.
* ``handle_request`` runs when the app sends ``addon_update_request``: it checks GitHub if
  needed, downloads and verifies the package (SHA-256), then installs it through
  ``update_manager``, which stops the server, reloads this add-on and starts the server again.
  Progress goes back to the phone as ``addon_update_status`` messages.

The phone only asks. It cannot send or choose a package: the source is always this add-on's
own GitHub releases, verified against their checksums. In the full edition the request arrives
on the encrypted control channel, so only a paired phone can make it.

Identical file in both editions. Main thread only (it touches update_manager and bpy timers).
"""

from __future__ import annotations

from . import github_updates, update_manager

# States sent to the app in addon_update_status.
CHECKING = "checking"
INSTALLING = "installing"
UP_TO_DATE = "up_to_date"
ONLINE_ACCESS_OFF = "online_access_off"
ERROR = "error"


def pong_fields(current_version) -> dict:
    """``{"addon_update": {...}}`` for the pong: what the app needs to offer an update."""
    info = {"online_access": github_updates.online_access_allowed(), "remote": True}
    ui = update_manager.get_ui_state()
    candidate = ui.get("received_version") or github_updates.get_state().get("latest") or ""
    try:
        newer = bool(candidate) and github_updates.parse_version(candidate) > tuple(current_version)
    except Exception:
        newer = False
    if newer:
        info["latest"] = candidate
        info["required"] = update_manager.update_kind(candidate, tuple(current_version)) == update_manager.UPDATE_KIND_REQUIRED
        info["ready"] = bool(ui.get("received_version"))
    return {"addon_update": info}


def handle_request(send) -> None:
    """Act on the phone's request. ``send(state, extra_dict)`` reports progress to the phone."""
    ui = update_manager.get_ui_state()
    if ui.get("phase") in (update_manager.PHASE_INSTALLING, update_manager.PHASE_RELOADING):
        send(INSTALLING, {"version": ui.get("received_version", "")})
        return
    if not github_updates.online_access_allowed():
        send(ONLINE_ACCESS_OFF, {})
        return
    if ui.get("received_version"):
        _install(send, ui["received_version"])
        return

    def done(state, message, latest):
        received = update_manager.get_ui_state().get("received_version")
        if state == github_updates.STATE_AVAILABLE and received:
            _install(send, received)
        elif state == github_updates.STATE_UP_TO_DATE:
            send(UP_TO_DATE, {"message": message, "version": latest})
        else:
            send(ERROR, {"message": message or "The update check failed."})

    if github_updates.start_check(manual=True, on_done=done):
        send(CHECKING, {})
    else:
        send(ERROR, {"message": github_updates.get_state().get("message") or "Could not start the update check."})


def _install(send, version: str) -> None:
    send(INSTALLING, {"version": version})

    def install_now():
        # A moment later, so the status above reaches the phone before the server stops.
        ok, message = update_manager.install_received_package()
        if not ok:
            send(ERROR, {"message": message})
        return None

    import bpy
    bpy.app.timers.register(install_now, first_interval=0.4)

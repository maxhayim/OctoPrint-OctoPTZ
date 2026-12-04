"""OctoPTZ — Follow. Control. Stream.

Physical PTZ camera control, automatic 3D print tracking and multi-protocol
streaming for OctoPrint.

This module stays import-light on purpose: worker subprocesses import
``octoprint_octoptz.workers.*`` and must not pull in OctoPrint. The plugin
implementation is loaded in ``__plugin_load__``.
"""

__version__ = "0.1.1"

__plugin_name__ = "OctoPTZ"
__plugin_version__ = __version__
__plugin_description__ = ("Follow. Control. Stream. Physical PTZ camera control, automatic "
                          "3D print tracking and multi-protocol streaming.")
__plugin_author__ = "Max Hayim"
__plugin_url__ = "https://github.com/maxhayim/OctoPrint-OctoPTZ"
__plugin_license__ = "AGPLv3"
__plugin_pythoncompat__ = ">=3.9,<4"


def __plugin_load__():
    from .plugin import OctoPTZPlugin

    global __plugin_implementation__
    global __plugin_hooks__

    plugin = OctoPTZPlugin()
    __plugin_implementation__ = plugin
    __plugin_hooks__ = {
        "octoprint.plugin.softwareupdate.check_config": plugin.get_update_information,
        "octoprint.access.permissions": plugin.get_additional_permissions,
        "octoprint.comm.protocol.gcode.sent": plugin.gcode_sent_hook,
        "octoprint.server.http.routes": plugin.stream_routes,
    }

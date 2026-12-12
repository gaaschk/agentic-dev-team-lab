"""CI only: answer loopback name lookups without the network.

On GitHub-hosted macOS runners, socket.gethostbyaddr("127.0.0.1") takes about
35 seconds before it returns "localhost" (measured in this workflow). Python's
http.server calls socket.getfqdn(host) while binding, so every real web server
the tests start (the restart and private-instance tests) misses its startup
deadline. This answers getfqdn for loopback addresses directly, as the hosts
file would. It changes nothing else and is loaded only through the workflow's
PYTHONPATH, never by the app itself.
"""
import socket

_getfqdn = socket.getfqdn
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def getfqdn(name=""):
    if name.strip() in _LOOPBACK:
        return "localhost"
    return _getfqdn(name)


socket.getfqdn = getfqdn

"""Start the LABS Billing on this computer (desktop testing with sample data).
Stop it with Ctrl+C or by closing this window."""
import socketserver
import sys
import threading
import webbrowser
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

if sys.version_info < (3, 9):
    sys.exit("Python 3.9 or newer is required. Install it from https://www.python.org/downloads/")

from billing import config
from billing.server import create_app


class _Server(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def serve(port=None):
    # 127.0.0.1 only: reachable from this computer, not from the network.
    return make_server("127.0.0.1", config.PORT if port is None else port, create_app(),
                       server_class=_Server, handler_class=_Quiet)


if __name__ == "__main__":
    if config.AUTH_MODE != "local":
        sys.exit("run.py is for desktop testing only. Hosted deployments start app.py with gunicorn.")
    try:
        server = serve()
    except OSError:
        sys.exit(f"Port {config.PORT} is already in use. Is billing already running?")
    url = f"http://localhost:{config.PORT}/"
    print("LABS Billing is running (desktop test mode, sample jobs and a pretend QuickBooks).")
    print(f"Open {url} in your browser. Keep this window open while you use it.")
    threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")

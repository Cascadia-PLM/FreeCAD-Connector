"""Starts the connector with FreeCAD's GUI and stops it at exit - one per FreeCAD process.

``autostart()`` is called while FreeCAD executes InitGui.py, i.e. before the
GUI exists, so it only schedules the real ``start()`` for when the event loop
runs. It runs whichever workbench is active (workbenches load lazily, the
connector must not wait for ours to be picked).

Nothing in here may ever break FreeCAD's startup: every entry point swallows
and logs its own failures.
"""
from __future__ import annotations

import atexit
import contextlib
import os
import sys
from typing import Any, Iterable, Iterator, List, NamedTuple, Optional

from .. import config as cfg
from ..plm.logger import Logger
from . import server

ENV_SWITCH = "CASCADIA_FREECAD_CONNECTOR"  # 0 / off / false: do not start
ENV_PORT = "CASCADIA_FREECAD_CONNECTOR_PORT"  # force one port instead of the first free one in the range
_OFF_VALUES = ("0", "off", "false")
_RETRY_MS = 250
_RECLAIM_MS = 5000


class _Running(NamedTuple):
    server: server.ConnectorServer
    pump: Any  # pump.GuiPump - Qt is only imported once we really start
    discovery_path: str
    logger: Logger
    reclaimer: Any  # the QTimer that keeps this FreeCAD discoverable (see _keep_discoverable)


_running: Optional[_Running] = None
_exit_hooks_installed = False


def enabled() -> bool:
    return os.environ.get(ENV_SWITCH, "").strip().lower() not in _OFF_VALUES


def autostart() -> None:
    """Called from InitGui.py: start the connector once FreeCAD's event loop runs."""
    if not enabled():
        return
    from ..gui.qt import QtCore

    QtCore.QTimer.singleShot(0, _start_when_loop_runs)


def _start_when_loop_runs() -> None:
    try:
        from ..gui.qt import QtCore

        if QtCore.QThread.currentThread().loopLevel() < 1:
            # Fired by a processEvents() during startup (splash screen, workbench loading, a
            # command-line script): FreeCAD is not ready to be driven yet. Look again shortly.
            QtCore.QTimer.singleShot(_RETRY_MS, _start_when_loop_runs)
            return
        start()
    except Exception as ex:  # noqa: BLE001 - the connector must never break FreeCAD
        try:
            Logger(cfg.get_logs_dir()).error("Connector: not started", ex)
        except Exception:  # noqa: BLE001
            pass


def start(ports: Optional[Iterable[int]] = None, discovery_path: Optional[str] = None,
          logger: Optional[Logger] = None) -> bool:
    """Start listening and publish the discovery file. Idempotent; GUI thread only (it creates the
    pump's QTimer). True when the connector is up - a failure is logged, never raised.

    The defaults are the contract's: the forced port from the environment or else the first free
    one in 27930..27945, and ``connector.json`` in the data dir. The arguments exist for tests.
    """
    global _running
    if _running is not None:
        return True
    logger = logger or Logger(cfg.get_logs_dir())
    pump = srv = reclaimer = None
    try:
        import FreeCAD as App

        from .methods import ConnectorMethods
        from .pump import GuiPump

        ports = list(ports) if ports is not None else _configured_ports()
        path = discovery_path or os.path.join(cfg.get_data_dir(), server.DISCOVERY_FILE_NAME)
        pump = GuiPump()
        methods = ConnectorMethods(logger, on_changed=_refresh_workbench, quiet=_workbench_kept_quiet)
        srv = server.ConnectorServer(methods.table(), pump, logger)
        port = srv.start(ports)
        pump.start()
        payload = server.discovery_payload(port, srv.token, cfg.ADDON_VERSION, ".".join(App.Version()[:3]))
        # Published last: whoever finds the file finds a connector that already answers.
        server.write_discovery_file(path, payload)
        reclaimer = _keep_discoverable(path, payload, logger)
    except Exception as ex:  # noqa: BLE001 - e.g. the forced port is taken: log it and stay off
        logger.error("Connector: not started", ex)
        if reclaimer is not None:
            reclaimer.stop()
        if pump is not None:
            pump.stop()
        if srv is not None:
            srv.stop()
        return False
    _running = _Running(srv, pump, path, logger, reclaimer)
    _install_exit_hooks()
    logger.info(f"Connector: listening on {server.HOST}:{port} (protocol {server.PROTOCOL_VERSION}); "
                f"discovery file {path}")
    return True


def stop() -> None:
    """Withdraw the discovery file and stop listening. Idempotent."""
    global _running
    running, _running = _running, None
    if running is None:
        return
    try:
        try:
            running.reclaimer.stop()  # first: it must not publish again what is about to be withdrawn
        except RuntimeError:
            pass  # the application (and the timer with it) is already gone
        # Only our own file: a FreeCAD started after this one has replaced it and stays discoverable.
        server.remove_discovery_file(running.discovery_path, os.getpid())
        running.pump.stop()
        running.server.stop()
        running.logger.info("Connector: stopped")
    except Exception as ex:  # noqa: BLE001
        running.logger.error("Connector: error while stopping", ex)


def _keep_discoverable(path: str, payload: Any, logger: Logger) -> Any:
    """A timer that publishes this FreeCAD again when the discovery file stops leading anywhere.

    There is one discovery file and the FreeCAD started last owns it. When that one exits it takes
    the file with it, and when it crashes it leaves it pointing at nothing - and this FreeCAD, its
    connector still running, could no longer be found. So it looks every few seconds: a file that
    is gone, or names a connector nobody answers for, is replaced with its own.
    """
    from ..gui.qt import QtCore

    def look() -> None:
        try:
            if server.reclaim_discovery_file(path, payload):
                logger.info(f"Connector: published again at {path} (the FreeCAD that owned it is gone)")
        except Exception as ex:  # noqa: BLE001 - try again at the next tick
            logger.debug(f"Connector: could not republish the discovery file: {ex}")

    timer = QtCore.QTimer(QtCore.QCoreApplication.instance())
    timer.setInterval(_RECLAIM_MS)
    timer.timeout.connect(look)
    timer.start()
    return timer


def _configured_ports() -> List[int]:
    forced = os.environ.get(ENV_PORT, "").strip()
    if not forced:
        return list(server.PORT_RANGE)
    try:
        port = int(forced)
    except ValueError:
        port = 0
    if not 0 < port < 65536:
        raise ValueError(f"{ENV_PORT}={forced!r} is not a TCP port")
    return [port]  # exactly this one: if it is taken the connector stays off rather than move


def _install_exit_hooks() -> None:
    global _exit_hooks_installed
    if _exit_hooks_installed:
        return
    _exit_hooks_installed = True
    atexit.register(stop)
    try:
        from ..gui.qt import QtCore

        app = QtCore.QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(stop)
    except Exception:  # noqa: BLE001 - atexit still covers it
        pass


# ----------------------------------------------------------------------
# The standalone workbench, when FreeCAD's GUI has loaded it
# ----------------------------------------------------------------------

def _workbench() -> Any:
    """The ``cascadia_plm.workbench`` module if InitGui.py imported it, else None. Looked up rather
    than imported: headless (FreeCADCmd, tests) it cannot be imported at all."""
    return sys.modules.get(__name__.rsplit(".", 2)[0] + ".workbench")


def _refresh_workbench() -> None:
    """Keep the workbench's status bar right after the connector changed a document. Only an
    existing controller is told - creating one here would auto-connect to the server."""
    controller = getattr(_workbench(), "_controller", None)
    if controller is not None:
        controller.on_doc_changed()


@contextlib.contextmanager
def _workbench_kept_quiet() -> Iterator[None]:
    """While the connector closes or reloads a document, the workbench does not ask whether to
    check it in: the bridge made that decision, and a modal prompt would stall its call."""
    workbench = _workbench()
    if workbench is None:
        yield
        return
    workbench.suppress_close_prompt = True
    try:
        yield
    finally:
        workbench.suppress_close_prompt = False

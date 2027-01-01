"""Offline behavioral tests for monitoring controller integration."""

import importlib.util
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from monitoring.measurement_tracker import MeasurementTracker


T0 = datetime(2027, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def controller_module(monkeypatch):
    """Load the controller with isolated Ryu substitutes."""

    names = [
        "ryu",
        "ryu.base",
        "ryu.base.app_manager",
        "ryu.controller",
        "ryu.controller.ofp_event",
        "ryu.controller.handler",
        "ryu.ofproto",
        "ryu.ofproto.ofproto_v1_3",
        "ryu.lib",
        "ryu.lib.hub",
    ]

    modules = {}

    for name in names:
        module = ModuleType(name)
        modules[name] = module
        monkeypatch.setitem(sys.modules, name, module)

        if "." in name:
            parent, child = name.rsplit(".", 1)
            setattr(modules[parent], child, module)

    modules["ryu.base.app_manager"].RyuApp = object

    events = modules["ryu.controller.ofp_event"]

    for name in [
        "EventOFPStateChange",
        "EventOFPPortStatsReply",
        "EventOFPPortStatus",
    ]:
        setattr(events, name, type(name, (), {}))

    handler = modules["ryu.controller.handler"]
    handler.MAIN_DISPATCHER = "main"
    handler.DEAD_DISPATCHER = "dead"
    handler.set_ev_cls = lambda *args, **kwargs: lambda fn: fn

    modules["ryu.ofproto.ofproto_v1_3"].OFP_VERSION = 4

    path = (
        Path(__file__).resolve().parents[1]
        / "monitoring"
        / "monitoring_controller.py"
    )

    spec = importlib.util.spec_from_file_location(
        "_test_monitoring_controller", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    return module


@pytest.fixture
def setup_controller(controller_module, monkeypatch):
    module = controller_module

    controller = module.MonitoringController.__new__(
        module.MonitoringController
    )

    controller.datapaths = {}
    controller.measurement_tracker = MeasurementTracker()
    rows = []

    controller._append_rows = lambda batch: rows.extend(batch)

    clock = SimpleNamespace(seconds=0)

    class FakeDatetime:
        @staticmethod
        def now(tz):
            return T0 + timedelta(seconds=clock.seconds)

    monkeypatch.setattr(module, "datetime", FakeDatetime)
    monkeypatch.setattr(
        module,
        "time",
        SimpleNamespace(
            monotonic=lambda: 100.0 + clock.seconds
        ),
    )

    return controller, rows, clock


def connect(controller, datapath):
    controller.state_change_handler(
        SimpleNamespace(datapath=datapath, state="main")
    )


def disconnect(controller, datapath):
    controller.state_change_handler(
        SimpleNamespace(datapath=datapath, state="dead")
    )


def reply(controller, datapath, tx, rx, port=2):
    stat = SimpleNamespace(
        port_no=port,
        tx_bytes=tx,
        rx_bytes=rx,
    )

    controller.port_stats_reply_handler(
        SimpleNamespace(
            msg=SimpleNamespace(
                datapath=datapath,
                body=[stat],
            )
        )
    )


def populate(controller, clock, datapath):
    connect(controller, datapath)

    clock.seconds = 0
    reply(controller, datapath, 1000, 2000)

    clock.seconds = 5
    reply(controller, datapath, 60001000, 345750)


def test_first_reply_establishes_baseline(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    connect(controller, datapath)
    reply(controller, datapath, 1000, 2000)

    assert rows == []
    assert controller.get_fresh_measurements() == []


def test_valid_reply_produces_compatible_csv(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)

    assert len(rows) == 1
    assert rows[0] == [
        (T0 + timedelta(seconds=5)).isoformat(),
        "0000000000000004",
        2,
        60001000,
        345750,
        96.0,
        0.55,
        96.0,
    ]

    snapshot = controller.get_fresh_measurements()
    assert len(snapshot) == 1
    assert snapshot[0].csv_row() == rows[0]


def test_counter_reset_does_not_write_false_zero(
    setup_controller
):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)

    clock.seconds = 10
    reply(controller, datapath, 10, 20)

    assert len(rows) == 1
    assert controller.get_fresh_measurements() == []


def test_invalid_counter_clears_port_state(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)

    clock.seconds = 10
    reply(controller, datapath, -1, 20)

    assert len(rows) == 1
    assert controller.get_fresh_measurements() == []

    clock.seconds = 15
    reply(controller, datapath, 70001000, 500000)

    assert len(rows) == 1


def test_disconnect_invalidates_measurements(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)
    disconnect(controller, datapath)

    assert controller.datapaths == {}
    assert controller.get_fresh_measurements() == []


def test_disconnected_datapath_reply_ignored(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)
    disconnect(controller, datapath)

    clock.seconds = 10
    reply(controller, datapath, 70001000, 500000)

    assert len(rows) == 1
    assert controller.get_fresh_measurements() == []


def test_replacement_connection_invalidates_old_state(
    setup_controller
):
    controller, rows, clock = setup_controller
    old = SimpleNamespace(id=4)
    new = SimpleNamespace(id=4)

    populate(controller, clock, old)
    connect(controller, new)

    assert controller.datapaths[4] is new
    assert controller.get_fresh_measurements() == []

    clock.seconds = 10
    reply(controller, new, 70001000, 500000)

    assert len(rows) == 1


def test_old_disconnect_does_not_remove_new_connection(
    setup_controller
):
    controller, rows, clock = setup_controller
    old = SimpleNamespace(id=4)
    new = SimpleNamespace(id=4)

    connect(controller, old)
    connect(controller, new)
    disconnect(controller, old)

    assert controller.datapaths[4] is new


def test_old_connection_reply_ignored(setup_controller):
    controller, rows, clock = setup_controller
    old = SimpleNamespace(id=4)
    new = SimpleNamespace(id=4)

    populate(controller, clock, old)
    connect(controller, new)

    clock.seconds = 10
    reply(controller, old, 70001000, 500000)

    assert len(rows) == 1
    assert controller.get_fresh_measurements() == []


def test_port_status_invalidates_measurement(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)

    controller.port_status_handler(
        SimpleNamespace(
            msg=SimpleNamespace(
                datapath=datapath,
                desc=SimpleNamespace(port_no=2),
            )
        )
    )

    assert controller.get_fresh_measurements() == []

    clock.seconds = 10
    reply(controller, datapath, 70001000, 500000)

    assert len(rows) == 1


@pytest.mark.parametrize("port", [0, -1, True, 0xFFFFFF00])
def test_invalid_ports_skipped(setup_controller, port):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    connect(controller, datapath)
    reply(controller, datapath, 1000, 2000, port)

    clock.seconds = 5
    reply(controller, datapath, 60001000, 345750, port)

    assert rows == []
    assert controller.get_fresh_measurements() == []


def test_stale_measurement_not_exposed(setup_controller):
    controller, rows, clock = setup_controller
    datapath = SimpleNamespace(id=4)

    populate(controller, clock, datapath)

    clock.seconds = 31

    assert controller.get_fresh_measurements() == []

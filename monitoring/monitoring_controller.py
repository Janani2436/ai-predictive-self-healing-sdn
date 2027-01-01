
"""
monitoring/monitoring_controller.py
LINUX-SIMULATION-REQUIRED

Phase 6 — Network Monitoring.

Collects real OpenFlow 1.3 port statistics from OVS switches
through Ryu and writes interval measurements to CSV.

This module does not fabricate end-to-end delay or packet loss.
Those measurements must be collected separately from Mininet hosts.
"""

import csv
import logging
import math
import os
import time
from datetime import datetime, timezone
from typing import Dict

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import (
    MAIN_DISPATCHER,
    DEAD_DISPATCHER,
    set_ev_cls,
)
from ryu.ofproto import ofproto_v1_3
from ryu.lib import hub

from monitoring.measurement import (
    PortCounterSample,
    normalize_dpid,
    OFPP_MAX,
)
from monitoring.measurement_tracker import MeasurementTracker


logger = logging.getLogger(__name__)

OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

DEFAULT_POLL_INTERVAL = 5.0
DEFAULT_OUTPUT = "logs/monitoring/port_stats.csv"
DEFAULT_LINK_CAPACITY_MBPS = 100.0


class MonitoringController(app_manager.RyuApp):
    """
    Ryu OpenFlow 1.3 application for real-time port statistics collection.

    The controller periodically requests OFPPortStats from every connected
    switch and calculates transmit throughput and utilization from byte
    deltas between polling intervals.
    """

    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.poll_interval = float(
            kwargs.get("poll_interval", DEFAULT_POLL_INTERVAL)
        )
        self.output_file = kwargs.get("output_file", DEFAULT_OUTPUT)
        self.link_capacity_mbps = float(
            kwargs.get("link_capacity_mbps", DEFAULT_LINK_CAPACITY_MBPS)
        )

        if not math.isfinite(self.poll_interval) or self.poll_interval <= 0:
            raise ValueError("Polling interval must be positive and finite.")

        self.datapaths: Dict[int, object] = {}
        self.measurement_tracker = MeasurementTracker(
            capacity_mbps=self.link_capacity_mbps
        )

        self._prepare_output_file()

        self.monitor_thread = hub.spawn(self._monitor)

        logger.info(
            "[RYU] MonitoringController initialised: "
            "interval=%.2fs capacity=%.2fMbps output=%s",
            self.poll_interval,
            self.link_capacity_mbps,
            self.output_file,
        )

    def _prepare_output_file(self) -> None:
        """Create the monitoring CSV and header if it does not exist."""
        directory = os.path.dirname(self.output_file)

        if directory:
            os.makedirs(directory, exist_ok=True)

        if not os.path.exists(self.output_file):
            with open(
                self.output_file, "w", newline="", encoding="utf-8"
            ) as fh:
                writer = csv.writer(fh)
                writer.writerow([
                    "timestamp",
                    "switch",
                    "port",
                    "tx_bytes",
                    "rx_bytes",
                    "tx_throughput_mbps",
                    "rx_throughput_mbps",
                    "utilization_pct",
                ])

    @set_ev_cls(
        ofp_event.EventOFPStateChange,
        [MAIN_DISPATCHER, DEAD_DISPATCHER],
    )
    def state_change_handler(self, ev) -> None:
        """Track active datapath connections and invalidate old state."""
        datapath = ev.datapath

        try:
            dpid = normalize_dpid(getattr(datapath, "id", None))
        except ValueError:
            logger.warning("[RYU] Invalid datapath ID")
            return

        if ev.state == MAIN_DISPATCHER:
            if self.datapaths.get(dpid) is not datapath:
                self.measurement_tracker.invalidate_switch(dpid)

            self.datapaths[dpid] = datapath

            logger.info(
                "[RYU] Monitoring switch connected: dpid=%s",
                self._fmt_dpid(dpid),
            )

        elif ev.state == DEAD_DISPATCHER:
            if self.datapaths.get(dpid) is not datapath:
                return

            self.datapaths.pop(dpid, None)
            self.measurement_tracker.invalidate_switch(dpid)

            logger.info(
                "[RYU] Monitoring switch disconnected: dpid=%s",
                self._fmt_dpid(dpid),
            )

    @set_ev_cls(
        ofp_event.EventOFPPortStatus,
        MAIN_DISPATCHER,
    )
    def port_status_handler(self, ev) -> None:
        """Invalidate measurements when a physical port changes."""
        msg = ev.msg
        datapath = msg.datapath

        if self.datapaths.get(datapath.id) is not datapath:
            return

        port_no = msg.desc.port_no

        if not 1 <= port_no < OFPP_MAX:
            return

        self.measurement_tracker.invalidate_port(
            datapath.id, port_no
        )

        logger.info(
            "[MONITOR] Port state invalidated: dpid=%s port=%s",
            self._fmt_dpid(datapath.id),
            port_no,
        )

    def _monitor(self) -> None:
        """Continuously request port statistics from connected switches."""
        while True:
            for datapath in list(self.datapaths.values()):
                try:
                    self._request_port_stats(datapath)

                except Exception:
                    logger.exception(
                        "[MONITOR] Port statistics request failed: dpid=%s",
                        self._fmt_dpid(datapath.id),
                    )

            hub.sleep(self.poll_interval)

    def _request_port_stats(self, datapath) -> None:
        """Send an OpenFlow port statistics request to one switch."""
        parser = datapath.ofproto_parser

        request = parser.OFPPortStatsRequest(
            datapath,
            0,
            datapath.ofproto.OFPP_ANY,
        )

        datapath.send_msg(request)

        logger.debug(
            "[OPENFLOW] Port statistics requested: dpid=%s",
            self._fmt_dpid(datapath.id),
        )

    @set_ev_cls(
        ofp_event.EventOFPPortStatsReply,
        MAIN_DISPATCHER,
    )
    def port_stats_reply_handler(self, ev) -> None:
        """Process validated interval measurements from OpenFlow counters."""
        datapath = ev.msg.datapath
        dpid = datapath.id

        if self.datapaths.get(dpid) is not datapath:
            return

        now = time.monotonic()
        timestamp = datetime.now(timezone.utc)
        rows = []

        for stat in ev.msg.body:
            port_no = stat.port_no

            if (
                isinstance(port_no, bool)
                or not isinstance(port_no, int)
                or not 1 <= port_no < OFPP_MAX
            ):
                continue

            try:
                sample = PortCounterSample(
                    dpid=dpid,
                    port_no=port_no,
                    timestamp=timestamp,
                    monotonic_time=now,
                    tx_bytes=stat.tx_bytes,
                    rx_bytes=stat.rx_bytes,
                )
            except (ValueError, AttributeError) as exc:
                self.measurement_tracker.invalidate_port(
                    dpid, port_no
                )

                logger.warning(
                    "[MONITOR] Invalid counters: dpid=%s port=%s: %s",
                    self._fmt_dpid(dpid),
                    port_no,
                    exc,
                )
                continue

            measurement = self.measurement_tracker.observe(sample)

            if measurement is not None:
                rows.append(measurement.csv_row())

        if rows:
            self._append_rows(rows)

    def get_fresh_measurements(
        self, now=None, max_age_seconds=30.0
    ):
        """Expose validated measurements for future routing decisions."""
        if now is None:
            now = datetime.now(timezone.utc)

        return self.measurement_tracker.fresh_snapshot(
            now, max_age_seconds
        )

    def _append_rows(self, rows) -> None:
        """Append monitoring measurements to the CSV."""
        with open(
            self.output_file, "a", newline="", encoding="utf-8"
        ) as fh:
            writer = csv.writer(fh)
            writer.writerows(rows)

        logger.info(
            "[MONITOR] Recorded %d port measurements",
            len(rows),
        )

    @staticmethod
    def _fmt_dpid(dpid: int) -> str:
        """Format a datapath ID consistently."""
        return f"{dpid:016x}"

"""
traffic/congestion_scenario.py

LINUX-SIMULATION-REQUIRED

Controlled high-rate traffic scenario for the smart-campus topology.

This module generates simultaneous UDP flows that share the H4 access link.
It does not assume or fabricate congestion results.
"""

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from traffic.traffic_generator import (
    save_traffic_result,
    start_iperf_client,
    start_iperf_server,
    stop_iperf_server,
    wait_for_server,
)

logger = logging.getLogger(__name__)


def run_congestion_scenario(
    network: Any,
    duration_seconds: int = 10,
    rate_mbps: float = 80.0,
) -> list[dict]:
    """
    Generate simultaneous competing high-rate UDP flows.

    Host pairs:
        H1 → H4 : UDP : port 5201
        H2 → H4 : UDP : port 5202

    Both flows share the A4-H4 100 Mbps access link.

    Both clients are started before either client is collected.
    Therefore, the flows overlap in time.
    """
    if duration_seconds <= 0:
        raise ValueError(
            "duration_seconds must be greater than zero"
        )

    if rate_mbps <= 0:
        raise ValueError(
            "rate_mbps must be greater than zero"
        )

    h1 = network.get("h1")
    h2 = network.get("h2")
    h4 = network.get("h4")

    flows = [
        (h1, h4, 5201),
        (h2, h4, 5202),
    ]

    servers = [
        start_iperf_server(h4, port=5201),
        start_iperf_server(h4, port=5202),
    ]

    clients = []

    try:
        wait_for_server()

        # Start all clients before waiting for any result.
        for source, destination, port in flows:
            start_time = time.time()

            process = start_iperf_client(
                source,
                destination.IP(),
                duration_seconds=duration_seconds,
                rate_mbps=rate_mbps,
                port=port,
            )

            clients.append(
                {
                    "process": process,
                    "source": source.name,
                    "destination_ip": destination.IP(),
                    "port": port,
                    "start_time": start_time,
                }
            )

        def collect_client_result(client):
            output, _ = client["process"].communicate()
            end_time = time.time()

            if client["process"].returncode != 0:
                raise RuntimeError(
                    f"iperf3 failed on {client['source']}; "
                    f"exit code={client['process'].returncode}; "
                    f"output={output}"
                )

            try:
                iperf_result = json.loads(output)
            except (json.JSONDecodeError, TypeError) as exc:
                raise RuntimeError(
                    f"Invalid iperf3 JSON from {client['source']}: "
                    f"{output}"
                ) from exc

            if not isinstance(iperf_result, dict):
                raise RuntimeError(
                    f"Invalid iperf3 JSON structure from "
                    f"{client['source']}"
                )

            if iperf_result.get("error"):
                raise RuntimeError(
                    f"iperf3 reported an error on "
                    f"{client['source']}: {iperf_result['error']}"
                )

            from traffic.traffic_generator import (
                extract_receiver_udp_stats,
            )

            receiver_stats = extract_receiver_udp_stats(
                iperf_result
            )

            if receiver_stats is None:
                raise RuntimeError(
                    f"Receiver-side UDP statistics missing for "
                    f"{client['source']}"
                )

            return {
                "timestamp": datetime.now().isoformat(),
                "start_time": client["start_time"],
                "end_time": end_time,
                "source": client["source"],
                "destination_ip": client["destination_ip"],
                "protocol": "udp",
                "port": client["port"],
                "duration_seconds": duration_seconds,
                "rate_mbps": rate_mbps,
                "raw_output": output,
                "iperf3": iperf_result,
                "receiver_stats": receiver_stats,
            }

        # Collect both processes concurrently so each completion
        # timestamp reflects its own process rather than loop order.
        with ThreadPoolExecutor(max_workers=len(clients)) as executor:
            results = list(
                executor.map(collect_client_result, clients)
            )

        for result in results:
            save_traffic_result(
                result,
                filename="congestion_traffic.jsonl",
            )

        logger.info(
            "[TRAFFIC] Simultaneous high-rate scenario "
            "completed: %d flows",
            len(results),
        )

        return results

    finally:
        for server in servers:
            stop_iperf_server(server)


def main() -> None:
    """
    Standalone execution is intentionally not implemented.

    The scenario requires an active CampusTopology Mininet network.
    """
    print(
        "congestion_scenario.py is a scenario module and must "
        "be invoked with an active CampusTopology Mininet network."
    )


if __name__ == "__main__":
    main()

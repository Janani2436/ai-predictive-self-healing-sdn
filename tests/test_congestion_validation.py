import json
from types import SimpleNamespace

import pytest

import traffic.congestion_scenario as scenario


VALID_OUTPUT = json.dumps({
    "start": {},
    "intervals": [],
    "end": {},
    "server_output_text": (
        "[  7] 0.00-10.00 sec 45.1 MBytes "
        "37.2 Mbits/sec 0.199 ms "
        "36417/69055 (52.7%) receiver"
    ),
})


class FakeProcess:
    def __init__(self, output=VALID_OUTPUT, returncode=0, state=None):
        self.output = output
        self.returncode = returncode
        self.state = state

    def communicate(self):
        if self.state is not None:
            assert self.state["started"] == 2
            self.state["collected"] += 1
        return self.output, None


def setup_scenario(monkeypatch, processes):
    state = {"started": 0, "collected": 0, "stopped": 0}
    saved = []

    hosts = {
        "h1": SimpleNamespace(name="h1", IP=lambda: "10.0.0.1"),
        "h2": SimpleNamespace(name="h2", IP=lambda: "10.0.0.2"),
        "h4": SimpleNamespace(name="h4", IP=lambda: "10.0.0.4"),
    }

    monkeypatch.setattr(
        scenario, "start_iperf_server",
        lambda *args, **kwargs: object()
    )
    monkeypatch.setattr(scenario, "wait_for_server", lambda: None)
    monkeypatch.setattr(
        scenario, "stop_iperf_server",
        lambda server: state.__setitem__("stopped", state["stopped"] + 1)
    )
    monkeypatch.setattr(
        scenario, "save_traffic_result",
        lambda result, **kwargs: saved.append(result)
    )

    def start_client(*args, **kwargs):
        process = processes[state["started"]]
        state["started"] += 1
        process.state = state
        return process

    monkeypatch.setattr(scenario, "start_iperf_client", start_client)

    return hosts, state, saved


def test_congestion_scenario_collects_both_flows(monkeypatch):
    hosts, state, saved = setup_scenario(
        monkeypatch,
        [FakeProcess(), FakeProcess()],
    )

    results = scenario.run_congestion_scenario(hosts)

    assert len(results) == 2
    assert len(saved) == 2
    assert state["started"] == 2
    assert state["collected"] == 2
    assert state["stopped"] == 2
    assert all("receiver_stats" in result for result in results)
    assert all(result["end_time"] >= result["start_time"] for result in results)


@pytest.mark.parametrize(
    "process, message",
    [
        (FakeProcess(output="{}", returncode=1), "exit code=1"),
        (FakeProcess(output="not valid json"), "Invalid iperf3 JSON"),
        (
            FakeProcess(output=json.dumps({"error": "connection refused"})),
            "connection refused",
        ),
        (
            FakeProcess(output=json.dumps({"start": {}, "end": {}})),
            "Receiver-side UDP statistics missing",
        ),
    ],
)
def test_congestion_scenario_rejects_invalid_flow(
    monkeypatch, process, message
):
    hosts, state, saved = setup_scenario(
        monkeypatch,
        [process, FakeProcess()],
    )

    with pytest.raises(RuntimeError, match=message):
        scenario.run_congestion_scenario(hosts)

    assert saved == []
    assert state["started"] == 2
    assert state["stopped"] == 2

from types import SimpleNamespace

import pytest

from traffic import phase5_runner


class FakeHost:
    def __init__(self, name, ip):
        self.name = name
        self._ip = ip

    def IP(self):
        return self._ip


class FakeNetwork:
    def __init__(self):
        self.hosts = [
            FakeHost("h1", "10.0.0.1"),
            FakeHost("h2", "10.0.0.2"),
            FakeHost("h3", "10.0.0.3"),
            FakeHost("h4", "10.0.0.4"),
        ]

    def get(self, name):
        return next(host for host in self.hosts if host.name == name)


@pytest.mark.parametrize(
    "scenario,label,results",
    [
        (
            "normal",
            "NORMAL",
            [
                {
                    "source": "h1",
                    "destination_ip": "10.0.0.2",
                    "start_time": 100.0,
                    "end_time": 110.0,
                    "rate_mbps": 5.0,
                },
                {
                    "source": "h3",
                    "destination_ip": "10.0.0.4",
                    "start_time": 111.0,
                    "end_time": 121.0,
                    "rate_mbps": 5.0,
                },
            ],
        ),
        (
            "congestion",
            "CONGESTION",
            [
                {
                    "source": "h1",
                    "destination_ip": "10.0.0.4",
                    "start_time": 200.0,
                    "end_time": 210.0,
                    "rate_mbps": 80.0,
                },
                {
                    "source": "h2",
                    "destination_ip": "10.0.0.4",
                    "start_time": 200.5,
                    "end_time": 210.5,
                    "rate_mbps": 80.0,
                },
            ],
        ),
    ],
)
def test_collect_scenario_uses_each_flows_own_window(
    monkeypatch, scenario, label, results
):
    captured = []

    def fake_collect_experiment(**kwargs):
        captured.append(kwargs)
        return "test.csv", "test_meta.json"

    monkeypatch.setattr(
        phase5_runner,
        "collect_experiment",
        fake_collect_experiment,
    )

    phase5_runner.collect_scenario_results(
        network=FakeNetwork(),
        results=results,
        scenario=scenario,
        label=label,
    )

    assert len(captured) == len(results)

    for actual, expected in zip(captured, results):
        assert actual["measurement_start_time"] == expected["start_time"]
        assert actual["measurement_end_time"] == expected["end_time"]
        assert actual["label"] == label


@pytest.mark.parametrize(
    "result",
    [
        {
            "source": "h1",
            "destination_ip": "10.0.0.2",
            "end_time": 110.0,
            "rate_mbps": 5.0,
        },
        {
            "source": "h1",
            "destination_ip": "10.0.0.2",
            "start_time": 100.0,
            "rate_mbps": 5.0,
        },
    ],
)
def test_collect_scenario_rejects_missing_timestamps(result):
    with pytest.raises(ValueError, match="missing"):
        phase5_runner.collect_scenario_results(
            network=FakeNetwork(),
            results=[result],
            scenario="normal",
            label="NORMAL",
        )


def test_collect_scenario_rejects_reversed_timestamps():
    result = {
        "source": "h1",
        "destination_ip": "10.0.0.2",
        "start_time": 120.0,
        "end_time": 110.0,
        "rate_mbps": 5.0,
    }

    with pytest.raises(ValueError, match="Invalid measurement window"):
        phase5_runner.collect_scenario_results(
            network=FakeNetwork(),
            results=[result],
            scenario="normal",
            label="NORMAL",
        )

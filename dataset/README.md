# Experimental Dataset

## Project

AI-Driven Predictive Self-Healing Software-Defined Networking with
Intelligent Topology Optimization for Smart Campus Networks.

Experiments use Mininet, Open vSwitch and a Ryu SDN controller.
All experimental measurements must come from actual simulations.
Synthetic data must never be presented as real experimental results.

## Directory Structure

- raw/: Original experimental CSV and metadata files.
- processed/: Cleaned and validated datasets.
- README.md: Dataset documentation.

Raw files must never be overwritten or modified during processing.

## Current Data Inventory

### Legacy experiments — 22 October 2026

- 2 normal CSV files: 90 rows each.
- 2 congestion CSV files: 54 rows each.
- Total: 4 CSV files and 288 rows.
- Schema: combined legacy format.

Keep these files separate until schema compatibility is established.

### Newer experiments — 8 and 10 November 2026

- 16 port-metrics CSV files: 36 rows each (576 stored rows).
- 16 flow-measurement CSV files: 1 row each (16 flow records).
- 16 companion metadata JSON files.

Total raw CSV rows across both generations: 880.

## Duplicate Observation Audit

The November port files contain 576 stored rows.
An audit identified 144 duplicate observations with identical
metric values and no conflicting metric groups.

Paired congestion flows share switch-port monitoring observations.

After deduplication:
- Normal: 288 unique port observations.
- Congestion: 144 unique port observations.
- Total: 432 unique port observations.

Deduplication must occur only in processed data.
Retain all independent flow-level records and preserve raw files.

## Newer Port-Metrics Schema

Each row represents a switch-port observation.

- experiment_id
- timestamp
- switch
- port
- tx_bytes
- rx_bytes
- tx_throughput_mbps
- rx_throughput_mbps
- utilization_pct

These are port-level measurements, not end-to-end flow measurements.

## Newer Flow-Measurement Schema

Each row represents one traffic flow experiment.

- experiment_id
- scenario
- source
- destination
- measurement_start_time
- measurement_end_time
- duration_seconds
- traffic_rate_mbps
- receiver_throughput_mbps
- receiver_packet_loss_pct
- receiver_jitter_ms
- post_scenario_ping_delay_ms
- post_scenario_ping_packet_loss_pct
- label

## Measurement Limitations

- Ping measurements were taken after traffic, not during congestion.
- Queue length is not currently measured.
- Link status is not currently measured.
- Do not invent or infer unavailable measurements.
- Port-level and flow-level records have different sampling
  granularities and must not be treated as interchangeable.

## Legacy Schema

The October combined schema contains timestamp, source, destination,
switch, port, throughput_mbps, delay_ms, packet_loss_pct,
utilization_pct, traffic_rate_mbps, queue_length, link_status and label.

Do not merge it with the newer schemas without a documented
compatibility audit.

## Provenance and Validation

Each newer experiment has a companion metadata JSON file.
Raw iperf3 output is retained in traffic logs.

The eight November congestion receiver measurements independently
re-extracted from embedded iperf3 server output matched their stored
receiver statistics.

Preserve experiment identifiers, measurement windows and metadata.

## Processing Rules

1. Preserve all raw experimental files.
2. Keep legacy and newer schemas separate until validated.
3. Deduplicate only in processed data.
4. Retain all independent flow records.
5. Validate timestamps, numeric values and labels.
6. Document transformations and exclusions.
7. Keep synthetic test data separate from experiments.

## Handover Status

- Mininet simulation: executed.
- Ryu/OpenFlow controller: executed.
- Normal and congestion experiments: collected.
- Receiver-statistics audit: 8/8 November congestion measurements matched.
- October legacy audit: completed; unavailable queue_length and
  link_status values confirmed as -1 across all 288 rows.
- Legacy compatibility: October and November schemas kept separate.
- November port duplicate audit: 144 exact duplicate observations
  identified; zero conflicting groups.
- Processed port dataset: 432 unique observations.
- Processed flow dataset: 16 independent flow records.
- Experiment provenance audit: all 16 experiment IDs matched.
- Processing manifest: generated.
- Raw experimental files: preserved unchanged.
- Final ML feature engineering and training dataset: pending.
- ML model development and integration: downstream task.

### Processed Dataset Files

Located in `dataset/processed/`:

- `processed_port_metrics.csv`
- `processed_flow_measurements.csv`
- `processing_manifest.json`

Port-level observations and flow-level measurements remain separate.
Shared port observations retain all associated experiment IDs.

The processed datasets have passed structural, row-count and
provenance checks. They are not yet a finalized ML training dataset.

## Academic Reporting

Clearly distinguish raw measurements, processed measurements,
derived features, unavailable measurements and synthetic test data.
Never report synthetic or unverified values as real experimental results.


derived features, unavailable measurements and synthetic test data.
Never report synthetic or unverified values as real experimental results.

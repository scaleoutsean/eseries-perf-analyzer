# Configuration

## Prepare data directories

This step is needed if you plan to run Compose stack, which requires data directories for Grafana and Victoria Metrics.

```sh
./scripts/setup-data-dirs.sh
```

`./data/[grafana,grafana-dashboards,vm]` will be created with correct permissions as a result.

I'm not even sure the second Grafana sub-directory (grafana-dashboards) is still required, but it may be if you want to upload own dashboards or something along those lines. They don't take up any space so it doesn't really matter.

## Optional VictoriaLogs

The `logs` Compose profile adds a VictoriaLogs syslog receiver for SANtricity
alerts and API/UI audit logs. It is not started by the default Compose command.
Start it alongside an existing stack with:

```sh
docker compose --profile logs up -d victorialogs
```

Configure SANtricity syslog forwarding to the Compose host on port `15514`
(UDP or TCP). VictoriaLogs stores logs in `./data/vl` with 30-day retention;
Compose creates the directory if needed. Disk usage depends on the volume of
logs, not just the retention period. On SELinux hosts use the same
`SELINUX_VOLUME_SUFFIX=,z` setting described in the README.

The HTTP API and UI are exposed at `http://HOSTNAME:9429`; for example:

```sh
curl -fsS http://localhost:9429/select/logsql/query \
  --data-urlencode 'query=app_name:StorageArray' \
  --data-urlencode 'limit=100'
```

These ports bypass Traefik. The HTTP API is unencrypted and unauthenticated,
and the TCP/UDP syslog listeners accept plaintext without sender authentication.
Restrict access to trusted hosts and networks using firewall rules; audit logs
can contain user, client and operation details. The supplied sample contains
both plain-text and JSON messages; parsing and event classification are not
configured by this service.

## Optional MCP server skeleton

The `mcp` profile provides a Go MCP server using Streamable HTTP. It only
supports the MCP handshake and an empty tool list: it does not yet query
VictoriaMetrics, VictoriaLogs or SANtricity, and does not need their credentials.

After preparing the proxy certificates, build and start it with Traefik:

```sh
docker compose --profile mcp up -d --build traefik mcp-server
```

Connect an MCP client to `https://localhost:8899/mcp`. Change the host port with
`MCP_PORT` if needed. The endpoint uses the existing Traefik certificate; the
client must trust its CA and the certificate must be valid for `localhost`.
Check the certificate with
`openssl x509 -in certs/proxy/proxy.crt -noout -ext subjectAltName`. Older or
custom proxy certificates may not include `localhost`; replace or regenerate
them with a suitable certificate before connecting. Changing the proxy
certificate also affects the existing Grafana and collector routes.
To regenerate only the proxy certificate with the existing EPA CA:

```sh
./scripts/gen_ca_tls_certs.py --service proxy --force-regenerate --download-eseries-cert no
```

This replaces the proxy key and certificate. Reload or restart Traefik if it
continues serving the previous certificate. Do not use this command to replace a
custom certificate without first checking its requirements.
Traefik reserves this localhost port even when the profile is disabled.

This development endpoint has no authentication. The published port is bound
only to the Docker host's IPv4 loopback interface; it is not intended for remote
use. Other containers on the Compose network can reach the MCP server directly,
so that network must also be trusted. Do not expose it remotely or add backend
credentials without designing authentication and authorization first.

The design and future investigation use case are in
[EPA_MCP.md](./mcp-server/EPA_MCP.md).

## Prepare TLS certificates

This step is required if you plan to run Victoria Metrics or Grafana as these require TLS certificates. If you provide your own, you can skip this step.

```sh
./scripts/gen_ca_tls_certs.py -h
```

You may use `all`, but reject E-Series certificate collection if your E-Series certificates are factory-shipped as you'd need to skip TLS validation on those from Collector in any case.

## Configure and test Collector's Prometheus service port

It is strongly recommended to just leave Collector's Prometheus port at 9080 as it is in `.env` and `collector.py` because there are dependencies (including in Traefik).

If you change Prometheus port to another value *and* want to use Victoria Metrics, set the same port in `./vm/prometheus.yml` before starting Victoria Metrics service. To scrape multiple Collectors from Victoria Metrics, add them to `./vm/prometheus.yml` or see `vm/prometheus-two-array.yml`.

Example test for `collector1` (if two collectors are used, the first one may be `collector1`):

```sh
# single collector setup, accessing from another Docker container
sudo docker exec vm wget -qO- http://collector:9080/metrics | head -3
# multi-collector setup depends on the name you gave it; by convention, in multi-array setups we use collector1
sudo docker exec vm wget -qO- http://collector1:9080/metrics | head -3
```

When scraping a single collector through Traefik: `https://hostname:9080/collector/metrics`.

## Configure Traefik

By default, you don't have to. Traefik simply routes external requests to `collector` and `grafana` **via HTTPS only**. Victoria Metrics accesses Collector from *within* the stack and without going through Traefik.

You may disable or remove `traefik` service if you do not wish to allow external access to Collector's metrics. If you deal with untrusted networks, `traefik.http.middlewares.*` can be configured to add rate limiting, and other features (such as authentication) can be added for extra security.

You may replace the self-generated Traefik TLS certificate with own by adding them to `./certs/proxy/` and optionally editing `./traefik_dynamic.yml` if your certificate file names are different. The CA certificate can be left in place so that Traefik can validate Grafana or potentially other TLS service (such as VM, if it's enabled for TLS access) behind it.

Note that Traefik presently does not validate self-signed TLS certificate created for Grafana because Traefik requires SAN information to match host name for which self-signed TLS certificates would have to be generated differently. Since Grafana is running within the same Compose stack and self-signed certificates aren't the right way in any case, HTTPS is used, but validation skipped. You may replace the Grafana certificate with valid TLS certificate on your own if you wish.

## Run Collector

These arguments and switches are available in Compose as well, although it is suggested to not change Prometheus port setting since that requires a change in Victoria Metrics as well - for external access, simply change the Traefik settings instead.

```sh
# 
pip install -r ./epa/requirements.txt
python3 ./epa/collector.py -h
usage: collector.py [-h] [-u USERNAME] [-p PASSWORD] [--api API [API ...]] 
    [--api-port API_PORT] [-t {60,120,300,600}] [-s] [-v] [--showFlashCache] [-f] [-a] [-d]
    [-b] [-ct] [-c] [-m] [-e] [-g] [-pw] [-en] [-i] [--debug] [--debug-force-config] 
    [--include INCLUDE [INCLUDE ...]] [--prometheus-port PROMETHEUS_PORT] 
    [--max-iterations MAX_ITERATIONS] [--capture [DIR]] [--no-verify-ssl]
```

Some of the more impactful arguments:

```sh
options:
  -h, --help            show this help message and exit
  -u USERNAME, --username USERNAME
                        Username to connect to the SANtricity API. Required. Default: 'monitor'. <String>
  -p PASSWORD, --password PASSWORD
                        Password for this user to connect to the SANtricity API. Required. Default: ''. <String>
  --api API [API ...]   The IPv4 address for the SANtricity API endpoint. Required. Example: --api 5.5.5.5 6.6.6.6. Port number is auto-set to:
                       '8443'. May be provided twice (for two controllers). <IPv4 Address>
  --api-port API_PORT   The port for the SANtricity API endpoint. Default: '8443'.
  -t {60,120,300,600}, --intervalTime {60,120,300,600}
                        Interval (seconds) to poll and export data from the SANtricity API. Default: 60. <Integer>
  -i, --showIteration   Outputs the current loop iteration. Optional. <switch>
  --debug               Enable debug logging to show detailed collection and filtering information. Optional. <switch>
  --debug-force-config  Force config data collection every iteration (for testing). Optional. <switch>
  --prometheus-port PROMETHEUS_PORT
                        Port for Prometheus metrics HTTP server. Default: 8080. Only used when --output includes prometheus.
  --max-iterations MAX_ITERATIONS
                        Maximum number of collection iterations to run (0 = unlimited). Useful for testing. Default: 0.
  --capture [DIR]       Capture SANtricity API request/response payloads to disk for replay or debugging. Optionally specify a directory; if omitted,              files are stored under ./captures/<timestamp>.
  --no-verify-ssl       Disable TLS/SSL certificate verification for SANtricity API connections. Use only in lab/dev environments with self-signed
                        certificates.
                        Default: False (verification enabled).
```

The simplest way to run when using the default `monitor` account:

```sh
pip install -r ./epa/requirements.txt
python3 ./epa/collector.py --api 1.2.3.4 --password monitor123 --no-verify-ssl 
```

Add `--debug --max-iterations 20 --capture /tmp/` to get debug logs for a 20 minute period (as some metrics are collected on a slow schedule).

**NOTE:** `--debug` may expose SANtricity credentials in Collector or Docker logs.

## Drive performance statistics

Drive performance collection prefers `/analyzed/drive-statistics`, replacing the `/analysed-drive-statistics` endpoint deprecated since SANtricity 12.10. This migration applies to every array model, independently of the newer transport-counter hardware allowlist below.

The legacy `eseries_disk_throughput_bytes_per_second` series keeps its name and values for compatibility, but is marked deprecated: it carries the analyzed API's MiB/s value despite its name. New consumers should use `eseries_disk_throughput_mebibytes_per_second`. The bundled disk dashboards use the new series multiplied by 1,048,576 when displaying bytes/s. This preserves existing external scrapers while providing correctly scaled bundled panels.

The paged response contains `statistics` and `tokenId`. The collector follows each single-use token using the `token-id` query parameter until `tokenId` is null. Pages contain historical periods newest-first, so only the first (newest) row for each drive is exported. The historical fetch window is at least 300 seconds, or the polling interval when that is longer; it does not change the array's analysis or averaging interval. Invalid pages, repeated tokens, and failed later pages are rejected rather than exporting partial results.

Older arrays fall back to `/analysed-drive-statistics` only when the initial replacement request returns HTTP 404 or 405. A successful empty statistics list is valid during warm-up and does not trigger fallback. Authentication failures, server failures, and malformed responses do not trigger fallback either. Drive-fetch failures are logged and skip drive updates for that cycle without preventing the remaining storage measurements from being collected.

Existing drive metric names, mappings, and units are unchanged. These remain array-calculated rates and averages, not raw counter deltas. The replacement and an actual disk-only collector cycle were verified against the EF80 12.1 simulator, returning all 24 drives without legacy fallback. Legacy fallback and multi-page history handling are covered by offline regression tests.

## SANtricity 12.1 host performance

Three additional analyzed-performance groups are enabled by default only when both the SANtricity release is 12.1 or later and the array model is positively identified as `EF50` or `EF80`. Unknown releases/models, E4000, EF600, and other models do not receive these new API calls. The allowlist is shared with transport capability discovery, and can be expanded when other models are verified.

| Measurement (`--include`) | API endpoint | Metric prefix | Identity labels beyond `sys_id`, `sys_name` |
| :--- | :--- | :--- | :--- |
| `host_performance` | `/analyzed/host-statistics` | `eseries_host_` | `host_id` |
| `host_interface_performance` | `/analyzed/host-interface-statistics` | `eseries_host_interface_` | `host_id`, `controller_id`, `interface_id` |
| `host_interface_lun_performance` | `/analyzed/host-interface-lun-statistics` | `eseries_host_interface_lun_` | `host_id`, `controller_id`, `interface_id`, `volume_id` |

For example:

```sh
python3 ./epa/collector.py --api 1.2.3.4 --password monitor123 --include host_performance host_interface_performance host_interface_lun_performance
```

All new host-performance metrics are **gauges**, including operation counts for the analyzed interval. They are not cumulative counters. Query `eseries_host_iops{operation="combined"}` directly, without `rate()`. No existing metric is renamed or retyped.

Each prefix exposes `iops` (`operation=read/write/other/combined`), `throughput_bytes_per_second` (`direction=read/write/combined`), `response_time_seconds`, `response_time_stddev_seconds`, `response_time_max_seconds`, `average_io_size_bytes`, `operations_per_interval` (each with the relevant read/write/combined `operation`), and `observed_timestamp_seconds`. Null/missing fields, negative readings, non-finite values, and invalid values are omitted; valid zeros remain visible. The observed timestamp is a gauge rather than a changing label, so consumers can detect repeated/stale analyzed observations without multiplying time series.

Average response times and their standard deviations are converted from milliseconds to seconds; maximum response times are converted from microseconds. Throughput is converted from source binary MB/s to bytes/s (the supplied physical EF80 captures confirm `IOPS * average operation size / 1048576` matches the source throughput). Operation sizes remain bytes. The host-LUN endpoint identifies volumes using `volumeId`; no numeric host LUN is inferred.

Paging, newest-first history selection, and the at-least-300-second history window follow drive collection, but host identities use the complete label dimensions above. `sourceController` identifies the source of the observation and is not substituted for the row's `controllerId`. There is no legacy host-performance fallback. Missing endpoints or successful empty responses back off for 15 minutes; HTTP 422 (including `insufficientStatisticsData`), other transient failures, and malformed responses retry after 60 seconds. A failed or empty group removes its old samples without affecting the others. Host-interface-LUN cardinality scales with host/interface/volume combinations; omit that group through selective `--include` collection when it is unnecessary.

Validation used supplied physical EF80 response captures: 1 host, 4 host/interface identities, and 120 host/interface/volume identities replayed to 17, 68, and 2040 gauge samples respectively. On the localhost EF80 simulator, `monitor` metadata and release discovery succeeded, but all three host endpoints returned HTTP 422 with `insufficientStatisticsData` and a stated 300-second source polling interval. Retry suppression and recovery attempts were verified; no populated host-performance metrics were validated live on the simulator. Real-array polling, EF50 behavior, and source averaging semantics still require lab validation.

## SANtricity 12.1 transport counters

The `nvmeof`, `rdma`, and `nvme_tcp_kernel` measurement groups are collected by default on arrays positively identified as `EF50` or `EF80` with SANtricity 12.1 or later. Other models, unknown model identifiers, and unknown releases are skipped. This initial allowlist deliberately excludes older arrays even when individual endpoints might return useful data. Both `EF50` and `EF80` model identifiers have been confirmed against live 12.1 simulators. No numeric model aliases are guessed.

To request only these groups:

```sh
python3 ./epa/collector.py --api 1.2.3.4 --password monitor123 --include nvmeof rdma nvme_tcp_kernel
```

The exporter reads `model` from storage-system metadata and checks the `management` release in firmware `codeVersions`, falling back to `bundleDisplay` when needed. It does not compare the separate RAID firmware version against 12.1. Eligibility is cached for 15 minutes and refreshed earlier when the observed model or firmware metadata changes. Failed or unknown release discovery is retried after 60 seconds.

New metrics have snake_case names and explicit Prometheus types:

| Example | Type | Meaning |
| :--- | :--- | :--- |
| `eseries_nvmeof_controllers` | Gauge | Current controller connections per interface |
| `eseries_nvmeof_keep_alive_timeouts_total` | Counter | Raw cumulative keep-alive timeouts |
| `eseries_nvmeof_queue_commands_total` | Counter | Commands by `queue` (`admin`/`io`) and `status` (`good`/`error`) |
| `eseries_rdma_receive_bytes_total` | Counter | Raw cumulative received bytes |
| `eseries_nvme_tcp_kernel_receive_bytes_total` | Counter | Raw cumulative kernel Ethernet received bytes |

All new metrics have `sys_id`, `sys_name`, `controller_id`, and `interface_id` labels. Connection-limit failures additionally use `limit`, and queue metrics use `queue`. The source fields are explicitly mapped in [epa/mappings.py](./epa/mappings.py); internal keys such as `ethernetRxStatistics` are not exported as metric names.

The collector exports absolute `raw` snapshots, not `relative` values or analysed endpoint averages. Use `rate(eseries_rdma_receive_bytes_total[5m])` for bytes per second, for example. A counter decrease is exported as a reset, not accumulated into an exporter-local counter. Existing metrics and dashboards retain their current names and behavior; this does not rename misleading legacy `_total` gauges or change their types.

Successful empty interface lists produce no statistics, not fabricated zero values. Missing, negative, or invalid numeric fields are omitted, while valid zeros are preserved. Fields marked `unknown` in `qualifiers.raw` are also omitted, including numeric zeros that are explicitly qualified as unknown. Empty/no-usable-data results and HTTP 404/405/501 responses back off for 15 minutes; other HTTP failures, timeouts, invalid JSON, and malformed payloads retry after 60 seconds. Backoff is per array and endpoint. Failed/empty endpoint samples and disappeared interfaces are removed from the export rather than held at their previous values. Discovery and endpoint failures are reported in collector logs.

RDMA `txWaitTime` and unicast/multicast breakdowns are intentionally excluded pending reliable definitions. Real hardware or documentation is needed to confirm counter semantics and accuracy.

Live validation on 2026-10-23 used an EF80 NVMe/RoCE simulator with `model: EF80`, management version `12.10.00.9024`, display version `12.10`, and separate RAID firmware `02.10.01.00`. Read-only requests using the supplied `admin` account succeeded with both system ID `1` and the array WWN. Two collector cycles exposed 128 NVMe-oF samples and 96 RDMA samples across eight interfaces, with valid Prometheus counter/gauge types and a healthy metrics HTTP endpoint. RDMA `symbolErrors` was marked unknown on all interfaces and correctly omitted.

The simulator returned successful empty interface lists for TCP kernel statistics despite identifying as EF80. The exporter produced no TCP kernel metrics and backed off after one request; a model match alone therefore does not guarantee populated counters. Firmware discovery ran once, and NVMe-oF/RDMA were fetched once per polling cycle. The exported values did not change between cycles, so counter progression and accuracy were not established. Populated TCP kernel responses remain fixture-tested only. Transport endpoint permissions under the `monitor` account remain unverified.

On 2026-10-25, read-only `admin` requests to an EF50 simulator confirmed `model`, controller `boardID`, and controller `modelName` all equal `EF50`, with management version `12.10.00.9024`, display version `12.10`, and RAID firmware `02.10.01.00`. Both the transport and host-performance gates accepted this identity unchanged. NVMe-oF returned eight interfaces and exported 128 samples; TCP kernel statistics returned two controllers with empty interface lists. RDMA returned HTTP 422 with `retcode: "0"` and `Value when an object has not been initialized`; all three host-performance endpoints returned HTTP 422 with `insufficientStatisticsData`. These results confirm EF50 identity and defensive handling, not real-hardware counter accuracy. The E4000 allowlist remains unchanged.

Offline regression tests cover HTTP failures, discovery caching, nested mappings, Prometheus types, counter resets, endpoint isolation, and selective collector cycles with mocked HTTP. With the collector requirements installed, run them from the checkout root:

```sh
PYTHONPATH=epa python3 -m unittest discover -s tests -p 'test_transport_metrics.py'
```

For live validation, first capture storage-system metadata and firmware `codeVersions` to confirm the model/release gate, then run the selected groups with `--capture --max-iterations 2`. Check access using the `monitor` account as well as response shapes and changes between successive `raw` snapshots. The checked HTTP helper is used by the new discovery/statistics paths and the existing live-statistics fetch; other legacy `.json()` callers retain their old behavior pending a separate migration.

## Configure Grafana data source in Victoria Metrics

Any Prometheus scraper (and database) can be used to scrape EPA Collector metrics through Traefik's external port. The EPA reference stack uses Victoria Metrics which accesses Collector by its Docker service name within the Compose stack.

If you run use this reference stack (Collector, Grafana, Victoria Metrics, Traefik), Grafana's data source will be created automatically when you run `docker compose up` after the above two steps and `grafana-init` container.

If you do it manually elsewhere:

![Configure Victoria Metrics Data Source](./images/epa_configuration_data_source_example_vm_01.png)

If you use **own** Grafana **and** choose to use Victoria Metrics from EPA stack:

- You need to expose the service port for `vm` service in docker-compose.yml to allow Grafana to reach Victoria Metrics from the outside. This may be done by proxying access to https://vm:8428 via Traefik, or by directly exposing Victoria Metrics' service
- Allow external access from Grafana to the Victoria Metrics port in Compose file (in Traefik or VM service definition)
- If you use Traefik to proxy access to VM, disable TLS certificate validation for VM the same way it is disabled for Grafana (see above in the Traefik section). Additionally, you may enable authentication on Traefik or limit access to the Grafana (source) IP

If you use own Grafana and own Prometheus scraper/database, Collector's Prometheus port is already exposed via Traefik. You can add extra options (TLS, authentication, rate limiting) to Traefik configuration if you wish.

## Down-sampling and retention for Victoria Metrics data

It's all done automatically by Victoria Metrics. Data retention is set to 90 days in the Compose YAML.

Refer to the Victoria Metrics documentation for the details on modifying values.

## Customizing Grafana data source

That's in `./grafana/provisioning/datasources/vm.yml`.

You could, for example, configure Victoria Metrics as a Prometheus data source or scrape Collector data by some other Prometheus-compatible database, in which case you'd want a different data source added to Grafana.

If you replace Victoria Metrics with Prometheus, the reference dashboards may need small changes, so perhaps try adding a new data source first (while leaving VM's "EPA" data source in place), and fully replace VM's "EPA" with a new Prometheus "EPA" if the dashboards work okay with your Prometheus data source.

## Calibration and testing

A minimal workload generator may be used to evaluate collection and visualization of metrics in EPA stack.

To use it, you must enable `volumes` for the service, create bind mounts and enable them by editing `docker-compose.yml` mount points. Also see [SCRIPTS](./scripts/SCRIPTS.md).

```sh
sudo docker compose --profile test up epa-fio-tester
```

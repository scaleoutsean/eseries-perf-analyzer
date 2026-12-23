"""Prometheus registry, metric publication, and HTTP exposition for EPA."""

import logging
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from urllib.parse import urlparse

from mappings import (
    FLASHCACHE_REALTIME_COUNTERS,
    PROMETHEUS_METRICS_CONFIG,
    SNAPSHOT_METRIC_DEFS,
    extract_field_keys,
    extract_tag_keys,
)

try:
    import prometheus_client
except ImportError:
    prometheus_client = None

PROMETHEUS_AVAILABLE = prometheus_client is not None
LOG = logging.getLogger("collector")


class _InactiveMetric:
    def labels(self, **kwargs):
        return self

    def time(self):
        return self

    def inc(self, *args):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False


class PrometheusExporter:
    def __init__(self):
        self.metrics = {}
        self.registry = None
        self.scrape_time = self.error_count = self.metric_count = _InactiveMetric()
        self._disk_series = {}
        self._disk_series_lock = Lock()
        self._failure_series = {}
        self._failure_series_lock = Lock()
        self._interface_alert_series = {}

    def configure(self, collectors=()):
        """Register static gauges and caller-provided snapshot collectors."""
        if not PROMETHEUS_AVAILABLE:
            raise RuntimeError("Prometheus client library is not available")

        registry = prometheus_client.CollectorRegistry()
        self.scrape_time = prometheus_client.Summary(
            "epa_scrape_duration_seconds",
            "Time spent scraping SANtricity",
            ["endpoint", "system"],
            registry=registry,
        )
        self.error_count = prometheus_client.Counter(
            "epa_scrape_errors_total",
            "Number of failures during collection",
            ["error_type", "endpoint", "system"],
            registry=registry,
        )
        self.metric_count = prometheus_client.Gauge(
            "epa_metrics_generated_total",
            "Number of metrics successfully generated",
            ["endpoint", "system"],
            registry=registry,
        )

        self.metrics = {
            measurement: {
                key: prometheus_client.Gauge(
                    config["name"], config["desc"], config["labels"], registry=registry
                )
                for key, config in metrics.items()
            }
            for measurement, metrics in PROMETHEUS_METRICS_CONFIG.items()
        }
        for measurement, definition in SNAPSHOT_METRIC_DEFS.items():
            base_name, desc, mapping, _ = definition
            tags = ["sys_id", "sys_name"] + extract_tag_keys(mapping)
            gauges = {
                "info": prometheus_client.Gauge(
                    f"{base_name}_info", f"{desc} info", tags, registry=registry
                )
            }
            for field in extract_field_keys(mapping):
                gauges[f"{measurement}_{field}"] = prometheus_client.Gauge(
                    f"{base_name}_{field}",
                    f"{desc} - {field}",
                    tags,
                    registry=registry,
                )
            self.metrics[measurement] = gauges

        for collector in collectors:
            registry.register(collector)
        self.registry = registry
        self._disk_series.clear()
        self._failure_series.clear()
        self._interface_alert_series.clear()

    def start(self, port, debug=False):
        """Start the scrape listener on a background thread."""
        handler = make_handler(self.registry, debug)

        def run_server():
            try:
                with ThreadingHTTPServer(("", port), handler) as server:
                    LOG.info("Prometheus metrics server started on port %s", port)
                    LOG.info("Metrics available at: http://0.0.0.0:%s/metrics", port)
                    server.serve_forever()
            except Exception as exc:
                LOG.error("Failed to start Prometheus server: %s", exc)

        Thread(target=run_server, daemon=True).start()

    def timed(self, endpoint_name):
        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                system_info = args[0] if args else {}
                name = (
                    system_info.get("name", "unknown")
                    if isinstance(system_info, dict)
                    else "unknown"
                )
                try:
                    with self.scrape_time.labels(
                        endpoint=endpoint_name, system=name
                    ).time():
                        return func(*args, **kwargs)
                except Exception:
                    self.error_count.labels(
                        error_type="execution", endpoint=endpoint_name, system=name
                    ).inc()
                    raise

            return wrapper

        return decorator

    def publish(self, measurement, tags, fields):
        """
        Send metrics to Prometheus.

        Args:
            measurement (str): Measurement name (e.g., 'disks', 'controllers')
            tags (dict): Tag dictionary with label values
            fields (dict): Field dictionary with metric values
        """
        if not PROMETHEUS_AVAILABLE:
            return

        if measurement not in self.metrics:
            LOG.debug(f"No Prometheus metrics defined for measurement: {measurement}")
            return

        measurement_metrics = self.metrics[measurement]

        try:
            self.metric_count.labels(
                endpoint=measurement, system=tags.get("sys_name", "unknown")
            ).inc(len(fields))
            if measurement == "disks":
                # Remove any tags that aren't in Prometheus label definition and ensure required labels exist
                dtags = {
                    "sys_id": tags.get("sys_id", "unknown"),
                    "sys_name": tags.get("sys_name", "unknown"),
                    "sys_tray": tags.get("sys_tray", "unknown"),
                    "sys_tray_slot": tags.get("sys_tray_slot", "unknown"),
                    "vol_group_name": tags.get("vol_group_name", "unknown"),
                }

                updates = []
                if "combined_iops" in fields and fields["combined_iops"] is not None:
                    updates.append(("iops", (), fields["combined_iops"]))

                for direction, field in [
                    ("read", "read_throughput"),
                    ("write", "write_throughput"),
                    ("combined", "combined_throughput"),
                ]:
                    if field in fields and fields[field] is not None:
                        updates.append(("throughput", (direction,), fields[field]))
                        updates.append(("throughput_mib", (direction,), fields[field]))

                for operation, field in [
                    ("read", "read_response_time"),
                    ("write", "write_response_time"),
                    ("combined", "combined_response_time"),
                ]:
                    if field in fields and fields[field] is not None:
                        updates.append(
                            ("response_time", (operation,), fields[field] / 1000.0)
                        )

                if (
                    "spareBlocksRemainingPercent" in fields
                    and fields["spareBlocksRemainingPercent"] is not None
                ):
                    updates.append(
                        (
                            "ssd_wear",
                            ("spare_blocks_remaining",),
                            fields["spareBlocksRemainingPercent"],
                        )
                    )
                if (
                    "percentEnduranceUsed" in fields
                    and fields["percentEnduranceUsed"] is not None
                ):
                    updates.append(
                        (
                            "ssd_wear",
                            ("endurance_used",),
                            fields["percentEnduranceUsed"],
                        )
                    )

                disk_key = (dtags["sys_id"], dtags["sys_tray"], dtags["sys_tray_slot"])
                base_labels = tuple(dtags.values())
                with self._disk_series_lock:
                    previous_labels, children = self._disk_series.get(
                        disk_key, (base_labels, set())
                    )
                    if previous_labels != base_labels:
                        for metric_key, extra_labels in children:
                            measurement_metrics[metric_key].remove(
                                *previous_labels, *extra_labels
                            )
                        children = set()
                    for metric_key, extra_labels, value in updates:
                        measurement_metrics[metric_key].labels(
                            *base_labels, *extra_labels
                        ).set(value)
                        children.add((metric_key, extra_labels))
                    self._disk_series[disk_key] = (base_labels, children)

            elif measurement == "controllers":
                # Controller IOPS
                for operation, field in [
                    ("read", "readIOps"),
                    ("write", "writeIOps"),
                    ("other", "otherIOps"),
                    ("combined", "combinedIOps"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["iops"].labels(
                            **tags, operation=operation
                        ).set(fields[field])

                # Controller throughput
                for direction, field in [
                    ("read", "readThroughput"),
                    ("write", "writeThroughput"),
                    ("combined", "combinedThroughput"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["throughput"].labels(
                            **tags, direction=direction
                        ).set(fields[field])

                # CPU utilization
                for metric, field in [
                    ("max", "maxCpuUtilization"),
                    ("average", "cpuAvgUtilization"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["cpu_utilization"].labels(
                            **tags, metric=metric
                        ).set(fields[field])

                # Cache hit rate
                if (
                    "cacheHitBytesPercent" in fields
                    and fields["cacheHitBytesPercent"] is not None
                ):
                    measurement_metrics["cache_hit"].labels(**tags).set(
                        fields["cacheHitBytesPercent"]
                    )

            elif measurement == "volumes":
                # Volume IOPS
                for operation, field in [
                    ("read", "read_iops"),
                    ("write", "write_iops"),
                    ("other", "other_iops"),
                    ("combined", "combined_iops"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["iops"].labels(
                            **tags, operation=operation
                        ).set(fields[field])

                # Volume throughput
                for direction, field in [
                    ("read", "read_throughput"),
                    ("write", "write_throughput"),
                    ("combined", "combined_throughput"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["throughput"].labels(
                            **tags, direction=direction
                        ).set(fields[field])

                # Volume response time
                for operation, field in [
                    ("read", "read_response_time"),
                    ("write", "write_response_time"),
                    ("combined", "combined_response_time"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["response_time"].labels(
                            **tags, operation=operation
                        ).set(fields[field] / 1000.0)

                # Map remaining fields from VOLUME_LIVE_MAPPING directly instead of 'raw_' iteration
                if "raw_stats" in measurement_metrics:
                    ignore_keys = {
                        "read_iops",
                        "write_iops",
                        "other_iops",
                        "combined_iops",
                        "read_throughput",
                        "write_throughput",
                        "combined_throughput",
                        "read_response_time",
                        "write_response_time",
                        "combined_response_time",
                    }
                    for field_key, field_val in fields.items():
                        if (
                            isinstance(field_val, (int, float))
                            and field_key not in ignore_keys
                        ):
                            measurement_metrics["raw_stats"].labels(
                                **tags, stat=field_key
                            ).set(field_val)

            elif measurement == "interface":
                # Interface IOPS
                for operation, field in [
                    ("read", "readIOps"),
                    ("write", "writeIOps"),
                    ("other", "otherIOps"),
                    ("combined", "combinedIOps"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["iops"].labels(
                            **tags, operation=operation
                        ).set(fields[field])

                # Interface throughput
                for direction, field in [
                    ("read", "readThroughput"),
                    ("write", "writeThroughput"),
                    ("combined", "combinedThroughput"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["throughput"].labels(
                            **tags, direction=direction
                        ).set(fields[field])

                # Queue depth
                for metric, field in [
                    ("total", "queueDepthTotal"),
                    ("max", "queueDepthMax"),
                ]:
                    if field in fields and fields[field] is not None:
                        measurement_metrics["queue_depth"].labels(
                            **tags, metric=metric
                        ).set(fields[field])

            elif measurement == "power":
                if "total_power" in fields and fields["total_power"] is not None:
                    measurement_metrics["total_power"].labels(**tags).set(
                        fields["total_power"]
                    )

            elif measurement == "temp":
                if "temp" in fields and fields["temp"] is not None:
                    measurement_metrics["temperature"].labels(**tags).set(
                        fields["temp"]
                    )

            elif measurement == "flashcache":
                # Bytes metrics
                for gauge_m in [
                    "availableBytes",
                    "allocatedBytes",
                    "populatedCleanBytes",
                    "populatedDirtyBytes",
                ]:
                    if gauge_m in fields and fields[gauge_m] is not None:
                        measurement_metrics["bytes"].labels(**tags, metric=gauge_m).set(
                            fields[gauge_m]
                        )

                # Component counts
                for comp_m in ["cached_volumes_count", "cache_drive_count"]:
                    if comp_m in fields and fields[comp_m] is not None:
                        measurement_metrics["components"].labels(
                            **tags, metric=comp_m
                        ).set(fields[comp_m])

                # Ops and Blocks
                for c in FLASHCACHE_REALTIME_COUNTERS:
                    if c in fields and fields[c] is not None:
                        if "Blocks" in c:
                            measurement_metrics["blocks"].labels(**tags, metric=c).set(
                                fields[c]
                            )
                        else:
                            measurement_metrics["ops"].labels(**tags, metric=c).set(
                                fields[c]
                            )

        except Exception:
            LOG.exception("Error sending %s metrics to Prometheus", measurement)

    def publish_failures(self, sys_id, sys_name, failure_response):
        """
        Create Prometheus metrics for current failures (for alerting).
        Always runs regardless of checksums for real-time alerting.
        """
        if not PROMETHEUS_AVAILABLE or "failures" not in self.metrics:
            return

        failure_gauge = self.metrics["failures"]["active_failures"]

        # Group failures by type, object_type, and object_ref for detailed metrics
        failure_counts = {}
        for failure in failure_response:
            failure_type = failure.get("failureType", "unknown")
            object_type = failure.get("objectType", "unknown")
            object_ref = failure.get("objectRef", "unknown")
            # Use object_ref directly, but handle None/null values
            if object_ref is None:
                object_ref = ""
            if not all(
                isinstance(value, str)
                for value in (failure_type, object_type, object_ref)
            ):
                raise ValueError("Expected string failure labels")
            key = (failure_type, object_type, object_ref)
            failure_counts[key] = failure_counts.get(key, 0) + 1

        with self._failure_series_lock:
            current_labels = set()
            for (
                failure_type,
                object_type,
                object_ref,
            ), count in failure_counts.items():
                labels = (sys_id, sys_name, failure_type, object_type, object_ref)
                failure_gauge.labels(*labels).set(count)
                current_labels.add(labels)
            if not current_labels:
                labels = (sys_id, sys_name, "none", "none", "")
                failure_gauge.labels(*labels).set(0)
                current_labels.add(labels)
            for labels in self._failure_series.get(sys_id, set()) - current_labels:
                failure_gauge.remove(*labels)
            self._failure_series[sys_id] = current_labels

        LOG.debug(
            f"Updated Prometheus failure metrics: {len(failure_counts)} failure types for system {sys_name}"
        )

    def publish_interface_alerts(self, sys_id, sys_name, samples):
        gauge = self.metrics["interface_alerts"]["interface_alert"]
        alert_count = sum(value == 1.0 for value in samples.values())
        if not alert_count:
            samples = {**samples, (sys_id, sys_name, "none", "0", "healthy"): 0.0}
        for labels, value in samples.items():
            gauge.labels(*labels).set(value)
        for labels in self._interface_alert_series.get(sys_id, set()) - samples.keys():
            gauge.remove(*labels)
        self._interface_alert_series[sys_id] = set(samples)
        return alert_count


def make_handler(registry, debug=False):
    """Bind a scrape handler to one exporter registry."""

    class PrometheusHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlparse(self.path).path.rstrip("/")
            if path == "/metrics":
                try:
                    payload = prometheus_client.generate_latest(registry)
                except Exception:
                    LOG.exception("Error generating Prometheus metrics")
                    self.send_error(500)
                    return
                self.send_response(200)
                self.send_header("Content-Type", prometheus_client.CONTENT_TYPE_LATEST)
                self.end_headers()
                self.wfile.write(payload)
            elif path == "/health":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"OK")
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            if debug:
                LOG.debug(
                    "Prometheus HTTP: %s - - [%s] %s\n",
                    self.client_address[0],
                    self.log_date_time_string(),
                    format % args,
                )

    return PrometheusHandler

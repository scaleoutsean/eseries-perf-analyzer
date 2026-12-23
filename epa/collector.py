#!/usr/bin/env python3
"""
Retrieves and collects data from the the NetApp E-Series API server
and sends exports via Prometheus

-----------------------------------------------------------------------------
Copyright (c) 2026 E-Series Perf Analyzer (scaleoutSean@Github (post-v3.0.0
commits) and NetApp, Inc (pre-v3.1.0 commits))
Licensed under the MIT License. See LICENSE in the project root for details.
-----------------------------------------------------------------------------
Repository: https://github.com/scaleoutsean/eseries-perf-analyzer
"""

import argparse
import concurrent.futures
import json
import logging
import math
import os
import random
import re
import sys
import time
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse

import requests
from api import (
    DEFAULT_API_TIMEOUT,
    decode_json,
    get_drive_statistics,
    get_json,
    release_version,
)
from exporter import PROMETHEUS_AVAILABLE, PrometheusExporter
from mappings import (
    CONFIG_DRIVES_MAPPING,
    CONFIG_STORAGE_POOLS_MAPPING,
    CONFIG_VOLUMES_MAPPING,
    CONFIG_WORKLOADS_MAPPING,
    DRIVE_MAPPING,
    FLASHCACHE_REALTIME_COUNTERS,
    HOST_GROUPS_MAPPING,
    HOSTS_MAPPING,
    PROMETHEUS_METRICS_CONFIG,
    SNAPSHOT_METRIC_DEFS,
    STORAGE_SYSTEM_GAUGE_KEYS,
    STORAGE_SYSTEM_INFO_KEYS,
    VOLUME_LIVE_MAPPING,
    apply_mapping,
    extract_tag_keys,
    flatten_dict_one_level,
)

exporter = PrometheusExporter()
transport_metrics = None
host_performance_metrics = None


DEFAULT_USERNAME = "monitor"
DEFAULT_PASSWORD = ""

DEFAULT_SYSTEM_NAME = ""
DEFAULT_SYSTEM_ID = ""
DEFAULT_SYSTEM_API_IP = ""

DEFAULT_SYSTEM_PORT = "8443"

# Live stats cumulative time counters are treated as microseconds and normalized to ms.
LIVE_TIME_COUNTER_TO_MS = 1.0 / 1000.0

__version__ = "4.2.2"

#######################
# LIST OF METRICS #####
#######################

# Naming convention: *_ANALYZED_* and *_LIVE_* refer to payload shape intent.
# Keep API paths exactly as implemented. Up to 12.1 some SANtricity endpoints use analysed, others analyzed.
# Since 12.1 all endpoints use available as "analyzed". "Analysed" are dimmed in Swagger for 12.1 - i.e. available, but deprecated.


FLASHCACHE_REALTIME_GAUGES = [
    "availableBytes",
    "allocatedBytes",
    "populatedCleanBytes",
    "populatedDirtyBytes",
    "cached_volumes_count",
    "cache_drive_count",
]


# Configuration for interface alerting
# Only includes interfaces with known JSON structure patterns
# Each config specifies the JSON path to the alert status field and the values that trigger an alert
INTERFACE_ALERT_CONFIG = {
    "iscsi": {
        "enabled": True,
        # Path to status in iSCSI interface object
        "alert_paths": ["interfaceData", "ethernetData", "linkStatus"],
        # Values that trigger alert (1=alert)
        "alert_values": ["down"],
    },
    "ib": {
        "enabled": True,
        # Path to status in IB interface object
        "alert_paths": ["physPortState"],
        # Values that trigger alert (1=alert)
        "alert_values": ["linkdown"],
    },
    "ethernet": {
        "enabled": True,
        # Path to status in management Ethernet interface
        "alert_paths": ["ethernet", "linkStatus"],
        # Values that trigger alert (1=alert)
        "alert_values": ["down"],
    },
    # FC, SAS omitted until JSON structure is confirmed in testing
    # Add additional interface types here after validating their JSON structure
}


#######################
# GLOBAL CACHE VARIABLES FOR CROSS-REFERENCING
#######################

# Cache for cross-referencing between configuration measurements
# Populated by collect_config_* functions, used by collect_config_volumes
_STORAGE_POOLS_CACHE = {}  # volumeGroupRef -> pool info
_HOSTS_CACHE = {}  # clusterRef -> host info
# Mega-cache from mappable-objects API - contains all volume and mapping data
_MAPPABLE_OBJECTS_CACHE = {}  # volumeRef -> complete volume object with mappings
# Cache for cross-referencing drive config (driveRef -> drive info)
_DRIVES_CACHE = {}  # driveRef -> drive info
# Cache for real-time volume statistics (volumeRef -> {timestamp, readOps, writeOps, etc.})
_VOLUME_STATS_CACHE = {}
# Cache for real-time controller statistics (controllerId -> cumulative counters)
_CONTROLLER_STATS_CACHE = {}
# Cache for live interface statistics (interfaceId -> {timestamp, readOps, writeOps, etc.})
_INTERFACE_STATS_CACHE = {}
# Cache for Flash Cache configuration (sys_id -> {flash_cache_id, flash_cache_name, ...})
_FLASHCACHE_METADATA_CACHE = {}
# Cache for Flash Cache real-time statistics (sys_id -> counter dict)
_FLASHCACHE_STATS_CACHE = {}
_CONFIG_COLLECTION_DUE = True
_UNFETCHED = object()

# Global controller index for consistent selection within a collection session
_CURRENT_CONTROLLER_INDEX = None

# Guard to avoid repeated warning spam for controllerId type normalization
_CONTROLLER_ID_TYPE_WARNING_EMITTED = False

# Optional capture settings for recording SANtricity API responses
CAPTURE_ENABLED = False
_CAPTURE_DIR = None
_CAPTURE_SEQUENCE = count()
_CAPTURE_LOCK = Lock()


def initialize_capture(target_dir):
    """Enable capture of SANtricity API request/response payloads."""
    global CAPTURE_ENABLED, _CAPTURE_DIR

    if target_dir:
        capture_path = Path(target_dir).expanduser()
    else:
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        capture_path = Path.cwd() / "captures" / timestamp

    capture_path.mkdir(parents=True, exist_ok=True)
    capture_path = capture_path.resolve()
    _CAPTURE_DIR = capture_path
    CAPTURE_ENABLED = True
    LOG.info("SANtricity API capture enabled; writing responses to %s", _CAPTURE_DIR)


def _serialize_capture_field(value):
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(key): _serialize_capture_field(val) for key, val in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_serialize_capture_field(item) for item in value]
    try:
        json.dumps(value)
        return value
    except TypeError:
        return repr(value)


def _capture_slug_from_url(url):
    path = urlparse(url).path or ""
    slug = path.strip("/").replace("/", "_") or "root"
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", slug)
    return slug[:80]


def _record_capture(
    method, url, kwargs, *, session, response=None, error=None, duration=None
):
    if not CAPTURE_ENABLED or _CAPTURE_DIR is None:
        return

    capture_entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "method": method.upper(),
        "url": url,
        "duration_seconds": duration,
        "request": {
            "params": _serialize_capture_field(kwargs.get("params")),
            "json": _serialize_capture_field(kwargs.get("json")),
            "data": _serialize_capture_field(kwargs.get("data")),
            "headers": _serialize_capture_field(dict(session.headers)),
        },
    }

    if kwargs.get("headers"):
        capture_entry["request"]["headers_override"] = _serialize_capture_field(
            kwargs["headers"]
        )

    if response is not None:
        capture_entry["response"] = {
            "status_code": response.status_code,
            "headers": _serialize_capture_field(dict(response.headers)),
            "body": _serialize_capture_field(response.text),
        }

    if error is not None:
        capture_entry["error"] = _serialize_capture_field(str(error))

    sequence = next(_CAPTURE_SEQUENCE)
    filename = _CAPTURE_DIR / f"{sequence:05d}_{_capture_slug_from_url(url)}.json"

    try:
        with _CAPTURE_LOCK:
            filename.write_text(
                json.dumps(capture_entry, indent=2, sort_keys=True), encoding="utf-8"
            )
        LOG.debug("Captured %s %s -> %s", method.upper(), url, filename.name)
    except OSError as exc:
        LOG.warning("Failed to write capture file %s: %s", filename, exc)


class CaptureSession(requests.Session):
    """requests.Session that records outbound requests when capture mode is enabled."""

    def request(self, method, url, **kwargs):  # pylint: disable=arguments-renamed
        kwargs.setdefault("verify", self.verify)
        kwargs.setdefault("timeout", DEFAULT_API_TIMEOUT)
        start_time = time.time()
        try:
            response = super().request(method, url, **kwargs)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            _record_capture(
                method,
                url,
                kwargs,
                session=self,
                error=exc,
                duration=time.time() - start_time,
            )
            raise

        _record_capture(
            method,
            url,
            kwargs,
            session=self,
            response=response,
            duration=time.time() - start_time,
        )
        return response


def populate_mappable_objects_cache(system_info):
    """
    Populate mega-cache from mappable-objects API containing all volume and mapping data.

    This function ALWAYS runs (regardless of --include filters) because
    volume/mapping correlation is required for performance data host mapping.

    Builds _MAPPABLE_OBJECTS_CACHE containing:
    - Volume information (name, volumeRef, volumeGroupRef, etc.)
    - Volume mappings (listOfMappings with mapRef)
    - Storage pool references (volumeGroupRef)

    Replaces the need for separate _VOLUME_NAME_CACHE and _VOLUME_MAPPINGS_CACHE.

    :param system_info: The JSON object of a storage_system
    """

    # Only run during config collection intervals
    if not should_collect_config_data():
        LOG.debug(
            "Skipping mappable objects cache population - not a config collection interval"
        )
        return

    try:
        # Set controller for consistent selection within this collection session
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()

        # Clear and populate mega-cache from mappable-objects API
        _MAPPABLE_OBJECTS_CACHE.clear()

        # Get comprehensive mapping data from mappable-objects API
        url = f"{get_controller('sys')}/{sys_id}/mappable-objects"
        mappable_objects_response = get_json(session, url)
        LOG.debug(
            "Retrieved %d mappable objects for mega-cache",
            len(mappable_objects_response),
        )

        # Build comprehensive cache indexed by volumeRef
        for obj in mappable_objects_response:
            volume_ref = obj.get("volumeRef")

            # Skip snapshot repository volumes
            if obj.get("label", "").startswith("repos_"):
                continue

            if volume_ref:
                _MAPPABLE_OBJECTS_CACHE[volume_ref] = obj
                LOG.debug(
                    "Cached mappable object: '%s' -> %s",
                    obj.get("label"),
                    volume_ref,
                )

        LOG.info(
            "Built mappable objects mega-cache with %d volume objects",
            len(_MAPPABLE_OBJECTS_CACHE),
        )

    except Exception as exc:  # pylint: disable=broad-exception-caught
        LOG.warning(
            "Could not retrieve mappable-objects for mega-cache: %s",
            exc,
        )
        LOG.warning("Performance collector host mapping may be incomplete")

    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


def populate_hosts_cache(system_info):
    """
    Populate _HOSTS_CACHE with host mappings to resolve performance data host mapping.
    This also runs on config collection intervals.
    """
    if not should_collect_config_data():
        return

    try:
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        sys_id = system_info.get("wwn", system_info.get("id"))
        session = get_session()

        # Get host and host-group configurations
        hosts_response = get_json(session, f"{get_controller('sys')}/{sys_id}/hosts")
        try:
            host_groups_response = get_json(
                session, f"{get_controller('sys')}/{sys_id}/host-groups"
            )
        except Exception as e:
            LOG.warning(f"Could not retrieve host-groups for cache: {e}")
            host_groups_response = []

        _HOSTS_CACHE.clear()

        # 1. Register Host Groups (even if empty, to map their IDs)
        for hg in host_groups_response:
            cluster_ref = hg.get("clusterRef", hg.get("id"))
            if cluster_ref and cluster_ref not in _HOSTS_CACHE:
                _HOSTS_CACHE[cluster_ref] = []

        # 2. Register Hosts
        for host in hosts_response:
            cluster_ref = host.get("clusterRef")
            host_ref = host.get("hostRef")
            host_info = {
                "name": host.get("name", host.get("label", "unknown")),
                "hostRef": host_ref,
                "id": host.get("id", "unknown"),
            }

            if cluster_ref:
                if cluster_ref not in _HOSTS_CACHE:
                    _HOSTS_CACHE[cluster_ref] = []
                _HOSTS_CACHE[cluster_ref].append(host_info)

                if (
                    cluster_ref == "0000000000000000000000000000000000000000"
                    and host_ref
                ):
                    _HOSTS_CACHE[host_ref] = [host_info]

        LOG.info(f"Built hosts cache with {len(_HOSTS_CACHE)} entries")

    except Exception as exc:
        LOG.warning(f"Could not retrieve hosts for cache: {exc}")

    finally:
        set_current_controller_index(None)


@exporter.timed("config_drives")
def collect_config_drives(system_info):
    """
    Collects drive configuration information for Prometheus
    :param system_info: The JSON object of a storage_system
    """
    # Early exit if not a config collection interval
    if not should_collect_config_data():
        LOG.info(
            "Skipping config_drives collection - not a scheduled interval "
            "(collected every 15 minutes)"
        )
        return

    try:
        # Set controller for consistent selection within this collection session
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()

        # Get drive configuration data from the API
        drive_url = f"{get_controller('sys')}/{sys_id}/drives"
        drives_response = _object_rows(get_json(session, drive_url), "drives")

        LOG.debug(
            "Retrieved %d drive configurations",
            len(drives_response),
        )

        for drive in drives_response:
            prom_metrics = apply_mapping(drive, CONFIG_DRIVES_MAPPING)

            # extract all string/label fields from prom_metrics
            extracted_labels = {
                "sys_id": sys_id,
                "sys_name": sys_name,
                "drive_ref": prom_metrics.pop("drive_ref", "unknown"),
                "serial_number": prom_metrics.pop("serial_number", "unknown"),
                "product_id": prom_metrics.pop("product_id", "unknown"),
                "drive_media_type": prom_metrics.pop("drive_media_type", "unknown"),
                "tray_id": str(prom_metrics.pop("tray_id", "unknown")),
                "slot_number": str(prom_metrics.pop("slot_number", "unknown")),
                "is_hot_spare": str(prom_metrics.pop("is_hot_spare", "")).lower(),
                "status": prom_metrics.pop("status", "unknown"),
                "volume_group_ref": prom_metrics.pop("volume_group_ref", "unknown"),
                "available": str(prom_metrics.pop("available", "")).lower(),
                "offline": str(prom_metrics.pop("offline", "")).lower(),
                "removed": str(prom_metrics.pop("removed", "")).lower(),
            }

            # Generate the info metric
            info_labels = {
                k: extracted_labels[k]
                for k in PROMETHEUS_METRICS_CONFIG["config_drives"]["info"]["labels"]
                if k in extracted_labels
            }
            exporter.metrics["config_drives"]["info"].labels(**info_labels).set(1.0)

            # The rest of the keys left in prom_metrics are the float-like config values
            for metric_key, val in prom_metrics.items():
                if metric_key in exporter.metrics["config_drives"] and val is not None:
                    metric_labels = {
                        k: extracted_labels[k]
                        for k in PROMETHEUS_METRICS_CONFIG["config_drives"][metric_key][
                            "labels"
                        ]
                        if k in extracted_labels
                    }
                    exporter.metrics["config_drives"][metric_key].labels(
                        **metric_labels
                    ).set(float(val))

    except (requests.RequestException, ValueError, TypeError, OverflowError) as exc:
        LOG.warning("Could not collect drive configuration for %s: %s", sys_name, exc)
    finally:
        set_current_controller_index(None)


#######################
# PARAMETERS ##########
#######################

NUMBER_OF_THREADS = 8

# Configuration data collection interval (in minutes)
# Config data changes infrequently, so collect every N minutes instead of every iteration
CONFIG_COLLECTION_INTERVAL_MINUTES = 15  # Collect config data every 15th minute

# LOGGING
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
LOG = logging.getLogger("collector")

# Disables reset connection warning message if the connection time is too long
try:
    logging.getLogger("requests.packages.urllib3.connectionpool").setLevel(
        logging.WARNING
    )
except (AttributeError, KeyError):
    # Fallback for different urllib3 configurations
    logging.getLogger("urllib3.connectionpool").setLevel(logging.WARNING)


#######################
# ARGUMENT PARSER #####
#######################

PARSER = argparse.ArgumentParser()

PARSER.add_argument(
    "-u",
    "--username",
    default=DEFAULT_USERNAME,
    type=str,
    required=False,
    help="Username to connect to the SANtricity API. "
    "Required. Default: '" + DEFAULT_USERNAME + "'. <String>",
)
PARSER.add_argument(
    "-p",
    "--password",
    default="",
    type=str,
    required=False,
    help="Password for this user to connect to the SANtricity API. "
    "Required. Default: '" + DEFAULT_PASSWORD + "'. <String>",
)
PARSER.add_argument(
    "--api",
    default="",
    nargs="+",
    required=False,
    help="The IPv4 address for the SANtricity API endpoint. "
    "Required. Example: --api 5.5.5.5 6.6.6.6. Port number is auto-set to: '"
    + DEFAULT_SYSTEM_PORT
    + "'. "
    "May be provided twice (for two controllers). <IPv4 Address>",
)
PARSER.add_argument(
    "--api-port",
    default=DEFAULT_SYSTEM_PORT,
    type=str,
    required=False,
    help="The port for the SANtricity API endpoint. Default: '"
    + DEFAULT_SYSTEM_PORT
    + "'.",
)
PARSER.add_argument(
    "-t",
    "--intervalTime",
    type=int,
    default=60,
    choices=[60, 120, 300, 600],
    help="Interval (seconds) to poll and export data from the SANtricity API. Default: 60. <Integer>",
)
PARSER.add_argument(
    "-s",
    "--showStorageNames",
    action="store_true",
    help="Outputs the storage array names found from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-v",
    "--showVolumeNames",
    action="store_true",
    default=0,
    help="Outputs the volume names found from the SANtricity API to console.  Optional. <switch>",
)
PARSER.add_argument(
    "--showFlashCache",
    action="store_true",
    default=False,
    help="Outputs the Flash Cache IDs, names, and real-time stats to console. Optional. <switch>",
)
PARSER.add_argument(
    "-f",
    "--showInterfaceNames",
    action="store_true",
    default=0,
    help="Outputs the interface names found from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-a",
    "--showVolumeMetrics",
    action="store_true",
    default=0,
    help="Outputs the volume payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-d",
    "--showDriveNames",
    action="store_true",
    default=0,
    help="Outputs the drive names found from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-b",
    "--showDriveMetrics",
    action="store_true",
    default=0,
    help="Outputs the drive payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-ct",
    "--showControllerMetrics",
    action="store_true",
    default=0,
    help="Outputs the controller payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-c",
    "--showSystemMetrics",
    action="store_true",
    default=0,
    help="Outputs the system payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-m",
    "--showMELMetrics",
    action="store_true",
    default=0,
    help="Outputs the MEL payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-e",
    "--showStateMetrics",
    action="store_true",
    default=0,
    help="Outputs the state payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-g",
    "--showInterfaceMetrics",
    action="store_true",
    default=0,
    help="Outputs the interface payload metrics from the SANtricity API to console. Optional. <switch>",
)
PARSER.add_argument(
    "-pw",
    "--showPower",
    action="store_true",
    default=0,
    help="Outputs the PSU reading to console. Optional. <switch>",
)
PARSER.add_argument(
    "-en",
    "--showSensor",
    action="store_true",
    default=0,
    help="Outputs the readings from environmental sensors (temperature) to console. Optional. <switch>",
)
PARSER.add_argument(
    "-i",
    "--showIteration",
    action="store_true",
    default=0,
    help="Outputs the current loop iteration. Optional. <switch>",
)
PARSER.add_argument(
    "--debug",
    action="store_true",
    default=False,
    help="Enable debug logging to show detailed collection and filtering information. Optional. <switch>",
)
PARSER.add_argument(
    "--debug-force-config",
    action="store_true",
    default=False,
    help="Force config data collection every iteration (for testing). Optional. <switch>",
)
PARSER.add_argument(
    "--include",
    nargs="+",
    required=False,
    help="Only collect specified measurements. Options: "
    "disks, interface, volumes, controllers, power, temp, "
    "host_performance, host_interface_performance, host_interface_lun_performance, "
    "failures, config_storage_pools, config_workloads, config_volumes, config_hosts, config_drives, flashcache. "
    "Example: --include disks interface. If not specified, "
    "all measurements are collected.",
)
PARSER.add_argument(
    "--prometheus-port",
    type=int,
    default=9080,
    help="Port for Prometheus metrics HTTP server. Default: 9080. Only used when --output includes prometheus.",
)
PARSER.add_argument(
    "--max-iterations",
    type=int,
    default=0,
    help="Maximum number of collection iterations to run (0 = unlimited). Useful for testing. Default: 0.",
)
PARSER.add_argument(
    "--capture",
    nargs="?",
    const="",
    default=None,
    metavar="DIR",
    help="Capture SANtricity API request/response payloads to disk for replay or debugging. "
    "Optionally specify a directory; if omitted, files are stored under ./captures/<timestamp>.",
)
PARSER.add_argument(
    "--no-verify-ssl",
    action="store_true",
    default=False,
    help="Disable TLS/SSL certificate verification for SANtricity API connections. "
    "Use only in lab/dev environments with self-signed certificates. "
    "Default: False (verification enabled).",
)

CMD = PARSER.parse_args()

if CMD.no_verify_ssl:
    try:
        requests.packages.urllib3.disable_warnings()
    except AttributeError:
        pass
    import warnings

    warnings.filterwarnings("ignore", message="Unverified HTTPS request")

if CMD.capture is not None:
    initialize_capture(CMD.capture)

# Set logging level based on debug flag
if CMD.debug:
    logging.getLogger().setLevel(logging.DEBUG)
    LOG.setLevel(logging.DEBUG)
    LOG.debug("Debug logging enabled")

# Conditional validation for database creation mode
# For normal operation, SANtricity API parameters are required
if not CMD.username:
    # Fall back to environment variable and finally DEFAULT_USERNAME if not provided
    CMD.username = os.getenv("USERNAME", DEFAULT_USERNAME)
    # If still not set, raise error
    if not CMD.username:
        PARSER.error("--username is required for normal operation")
if not CMD.password:
    PARSER.error("--password is required for normal operation")
if not CMD.api:
    PARSER.error("--api is required for normal operation")


# Define which measurements each collection function provides
FUNCTION_MEASUREMENTS = {
    "collect_config_interfaces": ["config_interfaces"],
    "collect_config_controllers": ["config_controllers"],
    "collect_storage_metrics": ["disks", "interface", "volumes"],
    "collect_controller_metrics": ["controllers"],
    "collect_transport_metrics": ["nvmeof", "rdma", "nvme_tcp_kernel"],
    "collect_host_performance_metrics": [
        "host_performance",
        "host_interface_performance",
        "host_interface_lun_performance",
    ],
    "collect_symbol_stats": ["power", "temp"],
    "collect_system_state": ["failures", "interface_alerts"],
    "collect_config_storage_pools": ["config_storage_pools"],
    "collect_config_workloads": ["config_workloads"],
    "collect_config_volumes": ["config_volumes", "config_volumes_summary"],
    "collect_config_volume_mappings": ["config_volume_mappings"],
    "collect_config_hosts": ["config_hosts", "config_host_groups"],
    "collect_config_drives": ["config_drives"],
    "collect_flashcache_stats": ["flashcache"],
    "collect_config_system": ["config_system"],
    "collect_config_snapshots_all": [
        "config_consistency_groups",
        "config_snapshot_groups",
        "config_repositories",
        "config_snapshot_images",
        "config_snapshot_volumes",
        "config_snapshot_group_util",
        "config_snapshot_volume_util",
        "config_consistency_group_members",
        "config_snapshot_schedules",
    ],
}

# Validate --include options if provided
if hasattr(CMD, "include") and CMD.include:
    valid_measurements = set()
    for measurements in FUNCTION_MEASUREMENTS.values():
        valid_measurements.update(measurements)

    invalid_measurements = [m for m in CMD.include if m not in valid_measurements]
    if invalid_measurements:
        PARSER.error(
            f"Invalid measurement(s) in --include: "
            f"{', '.join(invalid_measurements)}. "
            f"Valid options: {', '.join(sorted(valid_measurements))}"
        )

    LOG.info(
        f"Selective collection enabled. Including measurements: {', '.join(CMD.include)}"
    )
    LOG.debug(f"CMD.include value: {CMD.include}")
    LOG.debug(f"CMD.include type: {type(CMD.include)}")
else:
    LOG.info("Collecting all measurements (default behavior)")
    LOG.debug(f"CMD.include value: {CMD.include}")
    LOG.debug(f"CMD.include type: {type(CMD.include)}")

# Validate config collection interval against collector interval
collector_interval_minutes = CMD.intervalTime / 60.0
if CONFIG_COLLECTION_INTERVAL_MINUTES < collector_interval_minutes:
    PARSER.error(
        f"Config collection interval ({CONFIG_COLLECTION_INTERVAL_MINUTES} minutes) "
        f"cannot be less than collector interval ({collector_interval_minutes} minutes). "
        f"Config data cannot be collected more frequently than the collector runs."
    )


#######################
# HELPER FUNCTIONS ####
#######################


def should_collect_config_data():
    return CMD.debug_force_config or _CONFIG_COLLECTION_DUE


def write_to_outputs(json_body, measurement_type="metrics"):
    """
    Write metrics to configured outputs (Prometheus)

    Args:
        json_body (list): List of measurement dictionaries with tags and fields
        measurement_type (str): Type of measurement for logging purposes
    """
    # Stamp points client-side if caller didn't provide time so retries/batching
    # do not shift the effective measurement timestamp.
    point_time = int(datetime.now(UTC).timestamp())
    for metric in json_body:
        if isinstance(metric, dict) and "time" not in metric:
            metric["time"] = point_time


def get_session():
    """
    Returns a session with the appropriate content type and login information.
    :return: Returns a request session for the SANtricity API endpoint
    """
    request_session = CaptureSession()

    username = CMD.username
    password = CMD.password

    request_session.auth = (username, password)
    request_session.headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "netapp-client-type": "collector-" + __version__,
    }

    request_session.verify = not CMD.no_verify_ssl
    return request_session


def _get_live_statistics_snapshot(session, system_id):
    """Fetch live statistics payload once for reuse across collectors."""
    try:
        return get_json(
            session,
            f"{get_controller('sys')}/{system_id}/live-statistics",
        )
    except (requests.RequestException, ValueError) as exc:
        LOG.warning("Could not retrieve live statistics snapshot: %s", exc)
        return None


def _extract_live_stats_section(live_stats_payload, section_key):
    """Return list payload for a live statistics section across known payload shapes."""
    if isinstance(live_stats_payload, dict):
        section = live_stats_payload.get(section_key, [])
        if not isinstance(section, list):
            LOG.warning("Expected a list for live statistics section %s", section_key)
            return []
        return section

    if isinstance(live_stats_payload, list):
        type_map = {
            "volumeStats": "volume",
            "controllerStats": "controller",
            "interfaceStats": "interface",
        }
        mapped_type = type_map.get(section_key)
        if mapped_type:
            return [
                item
                for item in live_stats_payload
                if isinstance(item, dict) and item.get("type") == mapped_type
            ]

    return []


def _parse_stats_timestamp(stats, default_ts):
    """Parse observedTimeInMS/observedTime from stats payload to epoch seconds."""
    api_ts_val = stats.get("observedTimeInMS")
    if not api_ts_val:
        api_ts_val = stats.get("observedTime")

    if not api_ts_val:
        return float(default_ts)

    try:
        val = float(api_ts_val)
        if val > 100_000_000_000:
            return val / 1000.0
        return val
    except (TypeError, ValueError, OverflowError):
        try:
            if isinstance(api_ts_val, str) and "T" in api_ts_val:
                iso_str = api_ts_val.replace("Z", "+00:00")
                return datetime.fromisoformat(iso_str).timestamp()
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    return float(default_ts)


def _object_rows(payload, description):
    if not isinstance(payload, list) or any(
        not isinstance(row, dict) for row in payload
    ):
        raise ValueError(f"Expected a list of objects for {description}")
    return payload


def _dict_rows(payload, description):
    for row in payload:
        if isinstance(row, dict):
            yield row
        else:
            LOG.warning("Skipping non-object %s row", description)


def _live_values(stats, fields, default_ts):
    values = {field: float(stats.get(field, 0)) for field in fields}
    values["timestamp"] = _parse_stats_timestamp(stats, default_ts)
    if not all(math.isfinite(value) for value in values.values()):
        raise ValueError("Non-finite live statistics value")
    return values


def get_controller(query):
    """
    Returns a SANtricity API URL with param-based path.
    :return: Returns a SANtricity API URL path string to storage-systems or firmware
    """
    if query == "sys":
        api_path = "/devmgr/v2/storage-systems"
    elif query == "fw":
        api_path = "/devmgr/v2/firmware/embedded-firmware"
    else:
        LOG.error("Unsupported API path requested")
        raise ValueError(f"Unsupported query type: {query}")
    if (len(CMD.api) == 0) or (CMD.api is None) or (CMD.api == ""):
        storage_controller_ep = (
            "https://" + DEFAULT_SYSTEM_API_IP + ":" + CMD.api_port + api_path
        )
    elif len(CMD.api) == 1:
        storage_controller_ep = "https://" + CMD.api[0] + ":" + CMD.api_port + api_path
    else:
        if _CURRENT_CONTROLLER_INDEX is not None:
            controller = _CURRENT_CONTROLLER_INDEX
        else:
            controller = random.randrange(0, 2)
        storage_controller_ep = (
            "https://" + CMD.api[controller] + ":" + CMD.api_port + api_path
        )
        LOG.info(f"Controller selection: {storage_controller_ep}")
    return storage_controller_ep


def set_current_controller_index(index):
    """
    Set the current controller index for consistent selection within a collection session.
    :param index: Controller index (0 or 1) or None to reset
    """
    global _CURRENT_CONTROLLER_INDEX
    _CURRENT_CONTROLLER_INDEX = index


def get_drive_location(sys_id, session):
    """
    :param sys_id: Storage system ID (WWN) on the controller
    :param session: the session of the thread that calls this definition
    ::return: returns a dictionary containing the disk id matched up against
    the tray id it is located in:
    """
    hardware_list = get_json(
        session, f"{get_controller('sys')}/{sys_id}/hardware-inventory"
    )
    if not isinstance(hardware_list, dict):
        raise ValueError("Expected a hardware inventory object")
    tray_list = _object_rows(hardware_list.get("trays"), "inventory trays")
    drive_list = _object_rows(hardware_list.get("drives"), "inventory drives")
    tray_ids = {}
    drive_location = {}

    for tray in tray_list:
        if isinstance(tray.get("trayRef"), str):
            tray_ids[tray["trayRef"]] = tray.get("trayId")

    for drive in drive_list:
        try:
            location = drive["physicalLocation"]
            tray_id = _drive_position(tray_ids[location["trayRef"]])
            slot_id = _drive_position(location["slot"])
            drive_id = drive["driveRef"]
            if not isinstance(drive_id, str) or not drive_id:
                raise ValueError("missing drive reference")
        except (KeyError, TypeError, ValueError) as exc:
            LOG.warning(
                "Skipping incomplete inventory location for drive %r: %s",
                drive.get("driveRef"),
                exc,
            )
            continue
        drive_location[drive_id] = [
            tray_id,
            slot_id,
            str(drive.get("driveMediaType", "unknown")),
            drive.get("currentVolumeGroupRef"),
        ]
    return drive_location


def _drive_position(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("expected a numeric tray or slot")
    position = int(value)
    if position < 0:
        raise ValueError("negative tray or slot")
    return position


@exporter.timed("symbol_stats")
def collect_symbol_stats(system_info):
    """
    Collects temp sensor and PSU consumption (W) and posts them to Prometheus
    :param system_info: The JSON object
    """
    # Set controller for consistent selection within this collection session
    if len(CMD.api) > 1:
        set_current_controller_index(random.randrange(0, 2))

    try:
        session = get_session()
        json_body = []
        for measurement, endpoint in (
            ("power", "getEnergyStarData"),
            ("temp", "getEnclosureTemperatures"),
        ):
            if CMD.include and measurement not in CMD.include:
                continue
            try:
                response = get_json(
                    session,
                    f"{get_controller('sys')}/{sys_id}/symbol/{endpoint}",
                    params={"controller": "auto", "verboseErrorResponse": "false"},
                    timeout=(6.10, CMD.intervalTime * 2),
                )
                if not isinstance(response, dict):
                    raise ValueError(f"Expected an object from {endpoint}")
                tags = {"sys_id": sys_id, "sys_name": sys_name}
                if measurement == "power":
                    data = response.get("energyStarData")
                    if data is None:
                        continue
                    if not isinstance(data, dict):
                        raise ValueError("Expected an energyStarData object")
                    psu_total = data.get("totalPower")
                    if psu_total is None:
                        continue
                    if CMD.showPower:
                        LOG.info("PSU response (total): %s", psu_total)
                    points = [(tags, {"total_power": int(psu_total)})]
                else:
                    sensors = response.get("thermalSensorData")
                    if sensors is None:
                        continue
                    if CMD.showSensor:
                        LOG.info("Sensor response: %s", sensors)
                    points = []
                    for i, sensor in enumerate(order_sensor_response_list(sensors)):
                        try:
                            temp = int(sensor["currentTemp"])
                        except (KeyError, TypeError, ValueError, OverflowError) as exc:
                            LOG.warning(
                                "Skipping invalid temperature for %s: %s",
                                sensor["thermalSensorRef"],
                                exc,
                            )
                            continue
                        points.append(
                            (
                                {
                                    **tags,
                                    "sensor": sensor["thermalSensorRef"],
                                    "sensor_seq": f"sensor_{i}",
                                },
                                {"temp": temp},
                            )
                        )
                for point_tags, fields in points:
                    json_body.append(
                        {
                            "measurement": measurement,
                            "tags": point_tags,
                            "fields": fields,
                        }
                    )
                    exporter.publish(measurement, point_tags, fields)
            except (
                requests.RequestException,
                TypeError,
                ValueError,
                OverflowError,
            ) as exc:
                LOG.warning(
                    "Could not collect %s for %s: %s", measurement, sys_name, exc
                )
        write_to_outputs(json_body, "SYMbol V2 PSU and sensor readings")
    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


@exporter.timed("transport")
def collect_transport_metrics(system_info):
    """Collect supported SANtricity 12.1 transport snapshots."""
    if transport_metrics is None:
        return
    if len(CMD.api) > 1:
        set_current_controller_index(random.randrange(0, 2))
    try:
        transport_metrics.update(
            get_session(),
            system_info,
            get_controller("sys"),
            get_controller("fw"),
            CMD.include,
        )
    finally:
        set_current_controller_index(None)


@exporter.timed("host_performance")
def collect_host_performance_metrics(system_info):
    """Collect gated analyzed host, interface, and host-LUN performance."""
    if host_performance_metrics is None:
        return
    if len(CMD.api) > 1:
        set_current_controller_index(random.randrange(0, 2))
    try:
        host_performance_metrics.update(
            get_session(),
            system_info,
            get_controller("sys"),
            get_controller("fw"),
            CMD.include,
        )
    finally:
        set_current_controller_index(None)


def _collect_disk_metrics(system_info, json_body):
    sys_id, sys_name = system_info["wwn"], system_info["name"]
    if len(CMD.api) > 1:
        set_current_controller_index(random.randrange(0, 2))

    try:
        session = get_session()
        try:
            drive_stats_list = get_drive_statistics(
                session,
                f"{get_controller('sys')}/{sys_id}",
                statistics_fetch_time=max(300, CMD.intervalTime),
            )
        except (requests.exceptions.RequestException, ValueError) as exc:
            LOG.warning("Could not retrieve analyzed drive statistics: %s", exc)
            return
        if not drive_stats_list:
            return
        try:
            drive_locations = get_drive_location(sys_id, session)
        except (requests.RequestException, ValueError) as exc:
            LOG.warning("Could not retrieve drive locations for %s: %s", sys_name, exc)
            drive_locations = {}
        group_names = {}
        if any(
            not stats.get("volGroupName")
            and len(drive_locations.get(stats["diskId"], [])) > 3
            and drive_locations[stats["diskId"]][3]
            for stats in drive_stats_list
        ):
            try:
                pools = get_json(
                    session, f"{get_controller('sys')}/{sys_id}/storage-pools"
                )
                if not isinstance(pools, list) or any(
                    not isinstance(pool, dict) for pool in pools
                ):
                    raise ValueError(
                        "Expected a list of storage pools and volume groups"
                    )
                group_names = {
                    pool.get("volumeGroupRef") or pool.get("id"): pool.get("name")
                    or pool.get("label")
                    for pool in pools
                    if isinstance(pool.get("volumeGroupRef") or pool.get("id"), str)
                    and (pool.get("name") or pool.get("label"))
                }
            except (requests.exceptions.RequestException, ValueError) as exc:
                LOG.warning(
                    "Could not resolve drive storage groups for %s: %s", sys_name, exc
                )
        if CMD.showDriveNames:
            for stats in drive_stats_list:
                location_send = drive_locations.get(stats["diskId"])
                if location_send is not None:
                    LOG.info(
                        f"Tray{location_send[0]:02.0f}, Slot{location_send[1]:03.0f}"
                    )
                else:
                    LOG.warning(f"Could not find location for drive {stats['diskId']}")

        version = None
        try:
            version = release_version(
                get_json(session, f"{get_controller('fw')}/{sys_id}/versions")
            )
            if version is None:
                LOG.warning(
                    "Could not determine firmware release for %s; skipping SSD wear",
                    sys_name,
                )
        except (requests.RequestException, ValueError) as exc:
            LOG.warning(
                "Could not discover firmware for SSD wear on %s: %s", sys_name, exc
            )

        ssd_wear_dict = {}
        if version is not None and version >= (11, 80):
            try:
                drive_response = _object_rows(
                    get_json(session, f"{get_controller('sys')}/{sys_id}/drives"),
                    "SSD wear drive inventory",
                )

                for drive in drive_response:
                    if str(drive.get("driveMediaType")).lower() != "ssd":
                        continue

                    drive_id = drive.get("id") or drive.get("driveRef")
                    ssd_wear = drive.get("ssdWearLife")

                    if (
                        isinstance(drive_id, str)
                        and drive_id
                        and isinstance(ssd_wear, dict)
                    ):
                        wear_data = {}
                        if "spareBlocksRemainingPercent" in ssd_wear:
                            wear_data["spareBlocksRemainingPercent"] = ssd_wear[
                                "spareBlocksRemainingPercent"
                            ]
                        if "percentEnduranceUsed" in ssd_wear:
                            wear_data["percentEnduranceUsed"] = ssd_wear[
                                "percentEnduranceUsed"
                            ]

                        if wear_data:  # Only store if we have at least one metric
                            ssd_wear_dict[drive_id] = wear_data

                LOG.info(f"Found SSD wear data for {len(ssd_wear_dict)} drives")
            except (requests.exceptions.RequestException, KeyError, ValueError) as e:
                LOG.warning(f"Could not retrieve SSD wear statistics: {e}")
        elif version is not None:
            LOG.debug("SSD wear is unsupported on firmware %s", version)

        for stats in drive_stats_list:
            pdict = {}
            disk_location_info = drive_locations.get(stats["diskId"])

            # Try to get SSD wear data using diskId
            disk_id = stats.get("diskId")
            vol_group_name = stats.get("volGroupName")
            if (
                not vol_group_name
                and disk_location_info
                and len(disk_location_info) > 3
            ):
                group_ref = disk_location_info[3]
                if isinstance(group_ref, str):
                    vol_group_name = group_names.get(group_ref)

            if disk_id and ssd_wear_dict and disk_id in ssd_wear_dict:
                wear_data = ssd_wear_dict[disk_id]
                pdict = wear_data.copy()  # Copy the wear metrics dictionary
                wear_metrics = []
                if "spareBlocksRemainingPercent" in wear_data:
                    wear_metrics.append(
                        f"spareBlocks={wear_data['spareBlocksRemainingPercent']}%"
                    )
                if "percentEnduranceUsed" in wear_data:
                    wear_metrics.append(
                        f"enduranceUsed={wear_data['percentEnduranceUsed']}%"
                    )
                LOG.debug(
                    f"Found SSD wear data for drive {disk_id}: {', '.join(wear_metrics)}"
                )

            if pdict:
                fields_dict = apply_mapping(stats, DRIVE_MAPPING) | pdict
            else:
                fields_dict = apply_mapping(stats, DRIVE_MAPPING)

            # Apply field type coercion to match Prometheus exporter schema
            # Safely handle disk location info with fallbacks
            drive_media_type = "unknown"
            if disk_location_info is not None and len(disk_location_info) >= 2:
                tray_id = disk_location_info[0]
                slot_id = disk_location_info[1]
                if len(disk_location_info) > 2:
                    drive_media_type = disk_location_info[2]
            else:
                try:
                    tray_id = _drive_position(stats.get("trayRef"))
                    slot_id = _drive_position(stats.get("driveSlot"))
                except ValueError as exc:
                    LOG.warning(
                        "Skipping drive %s without a usable location: %s", disk_id, exc
                    )
                    continue

            disk_item = {
                "measurement": "disks",
                "tags": {
                    "sys_id": sys_id,
                    "sys_name": sys_name,
                    "sys_tray": f"{tray_id:02d}",
                    "sys_tray_slot": f"{slot_id:03d}",
                    "driveMediaType": drive_media_type,
                },
                "fields": fields_dict,
            }

            # Add volume group tag if available
            if vol_group_name:
                disk_item["tags"]["vol_group_name"] = vol_group_name
            if CMD.showDriveMetrics:
                LOG.info("Drive payload: %s", disk_item)
            if not CMD.include or disk_item["measurement"] in CMD.include:
                json_body.append(disk_item)
                # Send to Prometheus
                exporter.publish(
                    disk_item["measurement"], disk_item["tags"], disk_item["fields"]
                )

    finally:
        set_current_controller_index(None)


def collect_storage_metrics(system_info, live_stats_snapshot=_UNFETCHED):
    """Collect selected disk measurements and live interface and volume metrics."""
    sys_id, sys_name = system_info["wwn"], system_info["name"]
    json_body = []
    if not CMD.include or "disks" in CMD.include:
        _collect_disk_metrics(system_info, json_body)
    needs_live = not CMD.include or {"interface", "volumes"}.intersection(CMD.include)
    if needs_live and live_stats_snapshot is _UNFETCHED:
        live_stats_snapshot = _get_live_statistics_snapshot(get_session(), sys_id)

    if not CMD.include or "interface" in CMD.include:
        interface_stats_list = _extract_live_stats_section(
            live_stats_snapshot, "interfaceStats"
        )
        if not interface_stats_list:
            LOG.info("Live interface stats unavailable this iteration.")
        else:
            if CMD.showInterfaceNames:
                for stats in _dict_rows(interface_stats_list, "interface statistics"):
                    LOG.info(stats.get("interfaceId", stats.get("id", "unknown")))

            current_ts = time.time()
            produced_if_points = 0
            for stats in _dict_rows(interface_stats_list, "interface statistics"):
                interface_id = stats.get("interfaceId") or stats.get("id")
                if not isinstance(interface_id, str) or not interface_id:
                    LOG.warning(
                        "Skipping live interface statistics without an interface ID"
                    )
                    continue
                try:
                    current_values = _live_values(
                        stats,
                        (
                            "readOps",
                            "writeOps",
                            "otherOps",
                            "readBytes",
                            "writeBytes",
                            "readTimeTotal",
                            "writeTimeTotal",
                            "otherTimeTotal",
                            "queueDepthMax",
                            "queueDepthTotal",
                        ),
                        current_ts,
                    )
                except (TypeError, ValueError, OverflowError) as exc:
                    LOG.warning(
                        "Skipping invalid live statistics for interface %s: %s",
                        interface_id,
                        exc,
                    )
                    continue
                cache_key = (sys_id, interface_id)
                prev_stats = _INTERFACE_STATS_CACHE.get(cache_key)
                _INTERFACE_STATS_CACHE[cache_key] = current_values

                if not prev_stats:
                    continue

                if (
                    current_values["readOps"] < prev_stats["readOps"]
                    or current_values["writeOps"] < prev_stats["writeOps"]
                    or current_values["readBytes"] < prev_stats["readBytes"]
                    or current_values["writeBytes"] < prev_stats["writeBytes"]
                ):
                    LOG.debug(
                        f"Counter reset/rollback detected for interface {interface_id}, skipping"
                    )
                    continue

                dt = current_values["timestamp"] - prev_stats["timestamp"]
                if dt <= 0:
                    dt = 1

                delta_read_ops = current_values["readOps"] - prev_stats["readOps"]
                delta_write_ops = current_values["writeOps"] - prev_stats["writeOps"]
                delta_other_ops = current_values["otherOps"] - prev_stats["otherOps"]
                delta_read_bytes = current_values["readBytes"] - prev_stats["readBytes"]
                delta_write_bytes = (
                    current_values["writeBytes"] - prev_stats["writeBytes"]
                )
                delta_read_time = (
                    current_values["readTimeTotal"] - prev_stats["readTimeTotal"]
                )
                delta_write_time = (
                    current_values["writeTimeTotal"] - prev_stats["writeTimeTotal"]
                )
                delta_other_time = (
                    current_values["otherTimeTotal"] - prev_stats["otherTimeTotal"]
                )

                if delta_read_time < 0 or delta_write_time < 0 or delta_other_time < 0:
                    LOG.debug(
                        "Time counter reset/rollback detected for interface %s, skipping",
                        interface_id,
                    )
                    continue

                read_iops = delta_read_ops / dt
                write_iops = delta_write_ops / dt
                other_iops = delta_other_ops / dt
                combined_iops = (
                    delta_read_ops + delta_write_ops + delta_other_ops
                ) / dt
                read_throughput = delta_read_bytes / dt
                write_throughput = delta_write_bytes / dt
                combined_throughput = (delta_read_bytes + delta_write_bytes) / dt

                read_response_time = (
                    (delta_read_time / delta_read_ops) * LIVE_TIME_COUNTER_TO_MS
                    if delta_read_ops > 0
                    else 0
                )
                write_response_time = (
                    (delta_write_time / delta_write_ops) * LIVE_TIME_COUNTER_TO_MS
                    if delta_write_ops > 0
                    else 0
                )
                total_ops = delta_read_ops + delta_write_ops + delta_other_ops
                total_time = delta_read_time + delta_write_time + delta_other_time
                combined_response_time = (
                    (total_time / total_ops) * LIVE_TIME_COUNTER_TO_MS
                    if total_ops > 0
                    else 0
                )

                read_response_time = max(0.0, read_response_time)
                write_response_time = max(0.0, write_response_time)
                combined_response_time = max(0.0, combined_response_time)

                interface_fields = {
                    "averageReadOpSize": delta_read_bytes / delta_read_ops
                    if delta_read_ops > 0
                    else 0,
                    "averageWriteOpSize": delta_write_bytes / delta_write_ops
                    if delta_write_ops > 0
                    else 0,
                    "combinedIOps": combined_iops,
                    "combinedResponseTime": combined_response_time,
                    "combinedThroughput": combined_throughput,
                    "otherIOps": other_iops,
                    "queueDepthMax": current_values["queueDepthMax"],
                    "queueDepthTotal": current_values["queueDepthTotal"],
                    "readIOps": read_iops,
                    "readOps": delta_read_ops,
                    "readResponseTime": read_response_time,
                    "readThroughput": read_throughput,
                    "writeIOps": write_iops,
                    "writeOps": delta_write_ops,
                    "writeResponseTime": write_response_time,
                    "writeThroughput": write_throughput,
                }
                if_item = {
                    "measurement": "interface",
                    "tags": {
                        "sys_id": sys_id,
                        "sys_name": sys_name,
                        "interface_id": interface_id,
                        "channel_type": stats.get("channelType", "unknown"),
                    },
                    "fields": interface_fields,
                }

                if CMD.showInterfaceMetrics:
                    LOG.info("Interface payload: %s", if_item)

                if not CMD.include or if_item["measurement"] in CMD.include:
                    json_body.append(if_item)
                    exporter.publish(
                        if_item["measurement"], if_item["tags"], if_item["fields"]
                    )
                    produced_if_points += 1

            if produced_if_points == 0:
                LOG.info(
                    "No live interface deltas produced this iteration (first run or counter reset)"
                )

    if not CMD.include or "volumes" in CMD.include:
        volume_stats_list = _extract_live_stats_section(
            live_stats_snapshot, "volumeStats"
        )
        if not volume_stats_list:
            LOG.info("Live volume stats unavailable this iteration.")
        else:
            if CMD.showVolumeNames:
                for stats in _dict_rows(volume_stats_list, "volume statistics"):
                    LOG.info(stats.get("volumeName", stats.get("volumeId", "unknown")))

            current_ts = time.time()
            produced_points = 0
            for stats in _dict_rows(volume_stats_list, "volume statistics"):
                volume_name = stats.get("volumeName") or stats.get("volumeId")
                if not isinstance(volume_name, str) or not volume_name:
                    LOG.warning(
                        "Skipping live volume statistics without a volume name or ID"
                    )
                    continue
                if volume_name.startswith("repos_"):
                    LOG.debug(f"Skipping repository volume {volume_name}")
                    continue

                vol_ref = stats.get("volumeId") or stats.get("volumeRef") or volume_name
                if not isinstance(vol_ref, str):
                    LOG.warning(
                        "Skipping invalid live statistics reference for volume %s",
                        volume_name,
                    )
                    continue
                try:
                    current_values = _live_values(
                        stats,
                        (
                            "readOps",
                            "writeOps",
                            "otherOps",
                            "readBytes",
                            "writeBytes",
                            "readTimeTotal",
                            "writeTimeTotal",
                            "otherTimeTotal",
                            "flashCacheReadHitBytes",
                            "flashCacheReadHitOps",
                            "flashCacheReadHitTimeTotal",
                            "readHitBytes",
                            "readHitOps",
                            "writeHitBytes",
                            "writeHitOps",
                            "queueDepthMax",
                            "queueDepthTotal",
                        ),
                        current_ts,
                    )
                    mapped_api_stats = apply_mapping(stats, VOLUME_LIVE_MAPPING)
                except (TypeError, ValueError, OverflowError) as exc:
                    LOG.warning(
                        "Skipping invalid live statistics for volume %s: %s",
                        volume_name,
                        exc,
                    )
                    continue
                cache_key = (sys_id, vol_ref)
                prev_stats = _VOLUME_STATS_CACHE.get(cache_key)
                _VOLUME_STATS_CACHE[cache_key] = current_values

                if not prev_stats:
                    continue

                if (
                    current_values["readOps"] < prev_stats["readOps"]
                    or current_values["writeOps"] < prev_stats["writeOps"]
                    or current_values["readBytes"] < prev_stats["readBytes"]
                    or current_values["writeBytes"] < prev_stats["writeBytes"]
                ):
                    LOG.debug(
                        f"Counter reset/rollback detected for volume {volume_name}, skipping"
                    )
                    continue

                dt = current_values["timestamp"] - prev_stats["timestamp"]
                if dt <= 0:
                    dt = 1

                delta_read_ops = current_values["readOps"] - prev_stats["readOps"]
                delta_write_ops = current_values["writeOps"] - prev_stats["writeOps"]
                delta_other_ops = current_values["otherOps"] - prev_stats["otherOps"]
                delta_read_bytes = current_values["readBytes"] - prev_stats["readBytes"]
                delta_write_bytes = (
                    current_values["writeBytes"] - prev_stats["writeBytes"]
                )
                delta_read_time = (
                    current_values["readTimeTotal"] - prev_stats["readTimeTotal"]
                )
                delta_write_time = (
                    current_values["writeTimeTotal"] - prev_stats["writeTimeTotal"]
                )
                delta_other_time = (
                    current_values["otherTimeTotal"] - prev_stats["otherTimeTotal"]
                )
                delta_fc_hit_bytes = (
                    current_values["flashCacheReadHitBytes"]
                    - prev_stats["flashCacheReadHitBytes"]
                )
                delta_fc_hit_ops = (
                    current_values["flashCacheReadHitOps"]
                    - prev_stats["flashCacheReadHitOps"]
                )
                delta_fc_hit_time = (
                    current_values["flashCacheReadHitTimeTotal"]
                    - prev_stats["flashCacheReadHitTimeTotal"]
                )
                delta_read_hit_bytes = (
                    current_values["readHitBytes"] - prev_stats["readHitBytes"]
                )
                delta_read_hit_ops = (
                    current_values["readHitOps"] - prev_stats["readHitOps"]
                )
                delta_write_hit_bytes = (
                    current_values["writeHitBytes"] - prev_stats["writeHitBytes"]
                )
                delta_write_hit_ops = (
                    current_values["writeHitOps"] - prev_stats["writeHitOps"]
                )

                if (
                    delta_read_time < 0
                    or delta_write_time < 0
                    or delta_other_time < 0
                    or delta_fc_hit_time < 0
                ):
                    LOG.debug(
                        "Time counter reset/rollback detected for volume %s, skipping",
                        volume_name,
                    )
                    continue

                read_iops = delta_read_ops / dt
                write_iops = delta_write_ops / dt
                other_iops = delta_other_ops / dt
                combined_iops = (
                    delta_read_ops + delta_write_ops + delta_other_ops
                ) / dt
                read_throughput = delta_read_bytes / dt
                write_throughput = delta_write_bytes / dt
                combined_throughput = (delta_read_bytes + delta_write_bytes) / dt

                read_response_time = (
                    (delta_read_time / delta_read_ops) * LIVE_TIME_COUNTER_TO_MS
                    if delta_read_ops > 0
                    else 0
                )
                write_response_time = (
                    (delta_write_time / delta_write_ops) * LIVE_TIME_COUNTER_TO_MS
                    if delta_write_ops > 0
                    else 0
                )
                total_ops = delta_read_ops + delta_write_ops + delta_other_ops
                total_time = delta_read_time + delta_write_time + delta_other_time
                combined_response_time = (
                    (total_time / total_ops) * LIVE_TIME_COUNTER_TO_MS
                    if total_ops > 0
                    else 0
                )

                avg_read_op_size = (
                    delta_read_bytes / delta_read_ops if delta_read_ops > 0 else 0
                )
                avg_write_op_size = (
                    delta_write_bytes / delta_write_ops if delta_write_ops > 0 else 0
                )
                read_cache_util = (
                    (delta_read_hit_bytes / delta_read_bytes * 100.0)
                    if delta_read_bytes > 0
                    else 0
                )
                write_cache_util = (
                    (delta_write_hit_bytes / delta_write_bytes * 100.0)
                    if delta_write_bytes > 0
                    else 0
                )
                flash_cache_hit_pct = (
                    (delta_fc_hit_ops / delta_read_ops * 100.0)
                    if delta_read_ops > 0
                    else 0
                )
                flash_cache_resp = (
                    (delta_fc_hit_time / delta_fc_hit_ops) * LIVE_TIME_COUNTER_TO_MS
                    if delta_fc_hit_ops > 0
                    else 0
                )

                read_response_time = max(0.0, read_response_time)
                write_response_time = max(0.0, write_response_time)
                combined_response_time = max(0.0, combined_response_time)
                flash_cache_resp = max(0.0, flash_cache_resp)

                host_names = []
                volume_obj = _MAPPABLE_OBJECTS_CACHE.get(vol_ref)
                if not volume_obj:
                    for obj in _MAPPABLE_OBJECTS_CACHE.values():
                        if obj.get("label") == volume_name:
                            volume_obj = obj
                            break

                if volume_obj:
                    mappings = volume_obj.get("listOfMappings")
                    if mappings is not None and not isinstance(mappings, list):
                        LOG.warning(
                            "Ignoring invalid cached mappings for volume %s",
                            volume_name,
                        )
                        mappings = None
                    for mapping in _dict_rows(mappings or [], "volume mapping"):
                        map_ref = mapping.get("mapRef")
                        if isinstance(map_ref, str) and map_ref in _HOSTS_CACHE:
                            for host_info in _HOSTS_CACHE[map_ref]:
                                host_name = host_info.get("name", "unknown")
                                if (
                                    isinstance(host_name, str)
                                    and host_name not in host_names
                                ):
                                    host_names.append(host_name)

                volume_fields = {
                    "average_read_op_size": avg_read_op_size,
                    "average_write_op_size": avg_write_op_size,
                    "combined_iops": combined_iops,
                    "combined_response_time": combined_response_time,
                    "combined_throughput": combined_throughput,
                    "flash_cache_hit_pct": flash_cache_hit_pct,
                    "flash_cache_read_hit_bytes": delta_fc_hit_bytes / dt
                    if dt > 0
                    else 0,
                    "flash_cache_read_hit_ops": delta_fc_hit_ops / dt if dt > 0 else 0,
                    "flash_cache_read_response_time": flash_cache_resp,
                    "flash_cache_read_throughput": delta_fc_hit_bytes / dt
                    if dt > 0
                    else 0,
                    "other_iops": other_iops,
                    "read_cache_utilization": read_cache_util,
                    "read_hit_bytes": delta_read_hit_bytes / dt if dt > 0 else 0,
                    "read_hit_ops": delta_read_hit_ops / dt if dt > 0 else 0,
                    "read_iops": read_iops,
                    "read_ops": delta_read_ops,
                    "read_physical_iops": read_iops,
                    "read_response_time": read_response_time,
                    "read_throughput": read_throughput,
                    "write_cache_utilization": write_cache_util,
                    "write_hit_bytes": delta_write_hit_bytes / dt if dt > 0 else 0,
                    "write_hit_ops": delta_write_hit_ops / dt if dt > 0 else 0,
                    "write_iops": write_iops,
                    "write_ops": delta_write_ops,
                    "write_physical_iops": write_iops,
                    "write_response_time": write_response_time,
                    "write_throughput": write_throughput,
                    "mapped_host_names": ",".join(host_names) if host_names else "",
                    "mapped_host_count": len(host_names),
                }

                # Apply explicit JSON mapping for requested stats and inject to dictionary
                # Keep keys that do NOT duplicate manually calculated ones to prefer rates
                for m_k, m_v in mapped_api_stats.items():
                    if m_k not in volume_fields:
                        volume_fields[m_k] = m_v

                vol_item = {
                    "measurement": "volumes",
                    "tags": {
                        "sys_id": sys_id,
                        "sys_name": sys_name,
                        "vol_name": volume_name,
                    },
                    "fields": volume_fields,
                }

                if CMD.showVolumeMetrics:
                    LOG.info("Volume payload: %s", vol_item)

                if not CMD.include or vol_item["measurement"] in CMD.include:
                    json_body.append(vol_item)
                    exporter.publish(
                        vol_item["measurement"], vol_item["tags"], vol_item["fields"]
                    )
                    produced_points += 1

            if produced_points == 0:
                LOG.info(
                    "No live volume deltas produced this iteration (first run or counter reset)"
                )

    LOG.debug(f"collect_storage_metrics: Prepared {len(json_body)} measurements")
    write_to_outputs(json_body, "storage metrics")


def create_failure_dict_item(
    sys_id, sys_name, fail_type, obj_ref, obj_type, is_active, the_time
):
    item = {
        "measurement": "failures",
        "tags": {
            "sys_id": sys_id,
            "sys_name": sys_name,
            "failure_type": fail_type,
            "object_ref": obj_ref,
            "object_type": obj_type,
            "active": is_active,
        },
        "fields": {"name_of": sys_name, "type_of": fail_type},
        "time": the_time,
    }
    return item


@exporter.timed("system_failures")
def collect_system_failures(system_info, checksums):
    """
    Top-level function that collects failure data once and sends to Prometheus.
    Eliminates duplicate API calls when both outputs are enabled.
    """
    try:
        session = get_session()
        sys_id = system_info["wwn"]
        sys_name = system_info["name"]

        failure_response = get_json(
            session, f"{get_controller('sys')}/{sys_id}/failures"
        )
        if not isinstance(failure_response, list) or any(
            not isinstance(failure, dict) for failure in failure_response
        ):
            raise ValueError("Expected a list of failure objects")

        if PROMETHEUS_AVAILABLE:
            exporter.publish_failures(sys_id, sys_name, failure_response)

    except (requests.exceptions.RequestException, ValueError, RuntimeError) as exc:
        exporter.error_count.labels(
            error_type="collection",
            endpoint="system_failures",
            system=system_info["name"],
        ).inc()
        LOG.error(
            "Error collecting failure data for %s/%s: %s",
            system_info["name"],
            system_info["wwn"],
            exc,
        )


@exporter.timed("interface_alerts")
def collect_interface_alerts(system_info):
    """Collect interface alert information and update Prometheus metrics."""
    if not PROMETHEUS_AVAILABLE:
        return

    if "interface_alerts" not in exporter.metrics:
        logging.warning(
            "Prometheus metric 'interface_alerts' not available, skipping interface alert collection"
        )
        return

    sys_id = system_info.get("wwn", "unknown")
    sys_name = system_info.get("name", "unknown")

    try:
        session = get_session()

        controllers_response = get_json(
            session,
            f"{get_controller('sys')}/{sys_id}/graph/xpath-filter?query=/controller",
        )

        samples = {}

        for controller in _object_rows(
            controllers_response, "interface alert controllers"
        ):
            controller_id = _map_controller_id(
                controller.get("controllerRef", "unknown")
            )

            # Process management interfaces (wan0, wan1, etc.)
            net_interfaces = controller.get("netInterfaces", [])
            for interface in _object_rows(net_interfaces, "management interfaces"):
                iface_type = str(interface.get("interfaceType") or "").lower()

                if iface_type not in INTERFACE_ALERT_CONFIG:
                    LOG.debug(
                        "Skipping unconfigured management interface type: %s",
                        iface_type,
                    )
                    continue

                config = INTERFACE_ALERT_CONFIG[iface_type]
                if not config.get("enabled", False):
                    continue

                eth_data = interface.get("ethernet", {})
                if not isinstance(eth_data, dict):
                    raise ValueError("Expected a management interface ethernet object")
                interface_name = eth_data.get("interfaceName", "unknown")
                channel = str(eth_data.get("channel", 0))
                interface_ref = eth_data.get("interfaceRef", "unknown")
                labels = (
                    sys_id,
                    sys_name,
                    str(interface_ref),
                    channel,
                    f"mgmt_{iface_type}_{interface_name}",
                )

                current_obj = interface
                for path_segment in config["alert_paths"]:
                    if isinstance(current_obj, dict) and path_segment in current_obj:
                        current_obj = current_obj[path_segment]
                    else:
                        current_obj = None
                        break

                status_value = (
                    str(current_obj).lower() if current_obj is not None else ""
                )
                is_alert = status_value in config["alert_values"]
                samples[labels] = float(is_alert)

                if is_alert:
                    LOG.info(
                        "Management interface alert: %s controller %s %s (%s) ch=%s status=%s",
                        sys_name,
                        controller_id,
                        interface_name,
                        iface_type,
                        channel,
                        status_value,
                    )

            # Process storage service interfaces (iSCSI, FC, IB, SAS)
            host_interfaces = controller.get("hostInterfaces", [])
            for interface in _object_rows(host_interfaces, "storage interfaces"):
                iface_type = str(interface.get("interfaceType") or "").lower()

                if iface_type not in INTERFACE_ALERT_CONFIG:
                    LOG.debug(
                        "Skipping unconfigured storage interface type: %s", iface_type
                    )
                    continue

                config = INTERFACE_ALERT_CONFIG[iface_type]
                if not config.get("enabled", False):
                    continue

                type_obj = interface.get(iface_type, {})
                if not isinstance(type_obj, dict) or not type_obj:
                    continue

                current_obj = type_obj
                for path_segment in config["alert_paths"]:
                    if isinstance(current_obj, dict) and path_segment in current_obj:
                        current_obj = current_obj[path_segment]
                    else:
                        current_obj = None
                        break

                status_value = (
                    str(current_obj).lower() if current_obj is not None else ""
                )
                interface_ref = type_obj.get("interfaceRef", "unknown")
                channel = str(type_obj.get("channel", 0))

                if iface_type == "iscsi":
                    interface_data = type_obj.get("interfaceData", {})
                    if not isinstance(interface_data, dict):
                        raise ValueError("Expected an iSCSI interfaceData object")
                    ethernet_data = interface_data.get("ethernetData", {})
                    if not isinstance(ethernet_data, dict):
                        raise ValueError("Expected an iSCSI ethernetData object")
                    mac_address = ethernet_data.get("macAddress", "")
                    interface_id = f"{iface_type}_ch{channel}_{mac_address}"
                elif iface_type == "ib":
                    global_id = type_obj.get("globalIdentifier", "unknown")
                    interface_id = f"{iface_type}_ch{channel}_{global_id}"
                else:
                    interface_id = f"{iface_type}_ch{channel}_{interface_ref}"

                labels = (sys_id, sys_name, str(interface_ref), channel, interface_id)

                is_alert = status_value in config["alert_values"]
                samples[labels] = float(is_alert)

                if is_alert:
                    LOG.info(
                        "Storage interface alert: %s controller %s %s status=%s",
                        sys_name,
                        controller_id,
                        interface_id,
                        status_value,
                    )

        alert_count = exporter.publish_interface_alerts(sys_id, sys_name, samples)

        LOG.debug(
            "Updated Prometheus interface alert metrics: %d alerts for system %s",
            alert_count,
            sys_name,
        )

    except (requests.RequestException, ValueError, KeyError) as exc:
        LOG.warning(
            "Failed to collect interface alerts for system %s: %s",
            sys_name,
            exc,
        )


@exporter.timed("config_workloads")
def collect_config_workloads(system_info):
    """
    Collects workload configuration information
    :param system_info: The JSON object of a storage_system
    """

    # Early exit if not a config collection interval
    if not should_collect_config_data():
        LOG.info(
            "Skipping config_workloads collection - not a scheduled interval (collected every 15 minutes)"
        )
        return

    try:
        # Set controller for consistent selection within this collection session
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()
        json_body = []

        # Get workload configuration data from the API
        workloads_response = _object_rows(
            get_json(session, f"{get_controller('sys')}/{sys_id}/workloads"),
            "workloads",
        )
        LOG.debug(f"Retrieved {len(workloads_response)} workload configurations")

        for workload in workloads_response:
            # Flatten workloadAttributes manually before applying mapping
            attributes = workload.pop("workloadAttributes", None)
            if attributes is not None and not isinstance(attributes, list):
                LOG.warning(
                    "Ignoring invalid attributes for workload %r", workload.get("id")
                )
                attributes = None
            for attr in _dict_rows(attributes or [], "workload attribute"):
                val = attr.get("value")
                if isinstance(val, str) and val.lower() in ("true", "false"):
                    val = val.lower() == "true"
                workload[f"workloadAttributes_{attr.get('key')}"] = val

            config_fields = apply_mapping(workload, CONFIG_WORKLOADS_MAPPING)
            workload_config_item = {
                "measurement": "config_workloads",
                "tags": {
                    "sys_id": sys_id,
                    "sys_name": sys_name,
                    "id": workload.get("id", "unknown"),
                    "name": workload.get("name", "unknown"),
                },
                "fields": config_fields,
            }

            if not CMD.include or workload_config_item["measurement"] in CMD.include:
                if PROMETHEUS_AVAILABLE and "config_workloads" in exporter.metrics:
                    try:
                        exporter.metrics["config_workloads"]["info"].labels(
                            **workload_config_item["tags"]
                        ).set(1.0)
                    except Exception as e:
                        LOG.error(f"Prometheus label error: {e}")
                json_body.append(workload_config_item)
                LOG.debug(
                    f"Added config_workloads measurement for workload {workload.get('name', 'unknown')}"
                )
            else:
                LOG.debug(
                    "Skipped config_workloads measurement (not in --include filter)"
                )

    except (requests.RequestException, ValueError) as exc:
        LOG.warning("Could not collect workloads for %s: %s", sys_name, exc)
    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


@exporter.timed("config_volumes")
def collect_config_volume_mappings(system_info):
    """Collect volume to host mappings and expose as metrics"""
    try:
        sys_id = (
            system_info.get("wwn", system_info.get("id", "unknown"))
            if isinstance(system_info, dict)
            else str(system_info)
        )
        system_id_val = sys_id

        url = f"{get_controller('sys')}/{system_id_val}/volume-mappings"
        session = get_session()
        mappings = _object_rows(get_json(session, url), "volume mappings")
        for mapping in mappings:
            if (
                "lunMappingRef" in mapping
                and "lun" in mapping
                and "volumeRef" in mapping
                and "mapRef" in mapping
            ):
                item_tags = {
                    "storage_system": system_id_val,
                    "storage_system_name": system_info.get("name", "unknown")
                    if isinstance(system_info, dict)
                    else "unknown",
                    "lun_mapping_ref": str(mapping["lunMappingRef"]),
                    "lun": str(mapping["lun"]),
                    "volume_ref": str(mapping["volumeRef"]),
                    "type": str(mapping.get("type", "unknown")),
                    "map_ref": str(mapping["mapRef"]),
                }
                if (
                    "collect_config_volume_mappings" in exporter.metrics
                    and "info" in exporter.metrics["collect_config_volume_mappings"]
                ):
                    exporter.metrics["collect_config_volume_mappings"]["info"].labels(
                        **item_tags
                    ).set(1.0)
    except Exception as e:
        LOG.error(
            "Failed to collect volume mappings for system {}: {}".format(system_id_val if "system_id_val" in locals() else "unknown", e)
        )


def _map_controller_id(cid: str) -> str:
    """Map the long 24-character hexadecimal controller ID to 'A' or 'B'."""
    if not cid:
        return "unknown"
    cid_str = str(cid)
    if cid_str == "070000000000000000000001":
        return "A"
    elif cid_str == "070000000000000000000002":
        return "B"
    return cid_str


@exporter.timed("config_controllers")
def collect_config_controllers(system_info):
    """
    Collects controller configuration information using the upstream santricity_client reports.
    """
    if not should_collect_config_data():
        LOG.info("Skipping config_controllers collection - not a scheduled interval")
        return

    try:
        import random

        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()
        sys_id = system_info.get("wwn", system_info.get("id"))
        sys_name = system_info.get("name", "unknown")

        class EPCClient:
            def request(self, method, url, **kwargs):
                url = url.removeprefix("/")
                req_kwargs = {}
                if "params" in kwargs:
                    req_kwargs["params"] = kwargs["params"]
                if "json_payload" in kwargs:
                    req_kwargs["json"] = kwargs["json_payload"]
                if "data_payload" in kwargs:
                    req_kwargs["data"] = kwargs["data_payload"]

                full_url = f"{get_controller('sys')}/{sys_id}/{url}"
                return decode_json(session.request(method, full_url, **req_kwargs))

        try:
            from santricity_client.reports.controllers import controllers_report
            from santricity_client.resources.interfaces import InterfacesResource
        except ImportError:
            # Fallback if santricity_client is not copied exactly
            import os
            import sys

            sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
            from santricity_client.reports.controllers import controllers_report
            from santricity_client.resources.interfaces import InterfacesResource

        client = EPCClient()
        client.interfaces = InterfacesResource(client)

        results = controllers_report(client)
        for row in results:
            tags = {
                "sys_id": sys_id,
                "sys_name": sys_name,
                "controller_id": _map_controller_id(row.get("id", "unknown")),
                "controller_ref": str(row.get("controller_ref", "unknown")),
                "physical_location_label": str(
                    row.get("physical_location_label", "unknown")
                ),
            }
            if (
                "config_controllers" in exporter.metrics
                and "info" in exporter.metrics["config_controllers"]
            ):
                exporter.metrics["config_controllers"]["info"].labels(**tags).set(1.0)

    except Exception as e:
        LOG.error(f"Failed to collect config_controllers: {e}")
    finally:
        set_current_controller_index(None)


@exporter.timed("config_interfaces")
def collect_config_interfaces(system_info):
    """
    Collects hostside interface configuration information.
    """
    if not should_collect_config_data():
        LOG.info("Skipping config_interfaces collection - not a scheduled interval")
        return

    try:
        import random

        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()
        sys_id = system_info.get("wwn", system_info.get("id"))
        sys_name = system_info.get("name", "unknown")

        class EPCClient:
            def request(self, method, url, **kwargs):
                url = url.removeprefix("/")
                req_kwargs = {}
                if "params" in kwargs:
                    req_kwargs["params"] = kwargs["params"]
                if "json_payload" in kwargs:
                    req_kwargs["json"] = kwargs["json_payload"]
                if "data_payload" in kwargs:
                    req_kwargs["data"] = kwargs["data_payload"]

                full_url = f"{get_controller('sys')}/{sys_id}/{url}"
                return decode_json(session.request(method, full_url, **req_kwargs))

        try:
            from santricity_client.reports.interfaces_report import (
                hostside_interfaces_report,
            )
            from santricity_client.resources.interfaces import InterfacesResource
        except ImportError:
            import os
            import sys

            sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
            from santricity_client.reports.interfaces_report import (
                hostside_interfaces_report,
            )
            from santricity_client.resources.interfaces import InterfacesResource

        client = EPCClient()
        client.interfaces = InterfacesResource(client)

        results = hostside_interfaces_report(client)
        for row in results:
            tags = {
                "sys_id": sys_id,
                "sys_name": sys_name,
                "interface_id": str(row.get("interface_id", "unknown")),
                "controller_id": _map_controller_id(
                    row.get("controller_id", "unknown")
                ),
                "interface_ref": str(row.get("interface_ref", "unknown")),
                "protocol": str(row.get("protocol", "unknown")),
            }
            if (
                "config_interfaces" in exporter.metrics
                and "info" in exporter.metrics["config_interfaces"]
            ):
                exporter.metrics["config_interfaces"]["info"].labels(**tags).set(1.0)

    except Exception as e:
        LOG.error(f"Failed to collect config_interfaces: {e}")
    finally:
        set_current_controller_index(None)


@exporter.timed("config_system")
def collect_config_system(system_info):
    """
    Collects system overview information
    """
    if not should_collect_config_data():
        LOG.info("Skipping config_system collection - not a scheduled interval")
        return

    try:
        sys_id = system_info.get("wwn", system_info.get("id"))
        sys_name = system_info.get("name", "unknown")

        tags = {"storage_system": sys_id, "storage_system_name": sys_name}

        if "config_system" in exporter.metrics:
            # 1) Populate info gauge (metadata and strings)
            if "info" in exporter.metrics["config_system"]:
                metric_tags = dict(tags)
                for key, nice_name, conv_func in STORAGE_SYSTEM_INFO_KEYS:
                    val = system_info.get(key, "")
                    if conv_func and val:
                        try:
                            val = conv_func(val)
                        except Exception:
                            pass
                    metric_tags[nice_name] = str(val)
                exporter.metrics["config_system"]["info"].labels(**metric_tags).set(1.0)

            # 2) Populate independent numeric gauges for changing stats
            for key, nice_name, conv_func in STORAGE_SYSTEM_GAUGE_KEYS:
                val = system_info.get(key)
                if val is not None:
                    if conv_func:
                        try:
                            val = conv_func(val)
                        except Exception:
                            pass

                    try:
                        fval = float(val)
                        if nice_name in exporter.metrics["config_system"]:
                            exporter.metrics["config_system"][nice_name].labels(
                                **tags
                            ).set(fval)
                    except (ValueError, TypeError):
                        continue

    except Exception as e:
        LOG.error(f"Failed to collect system info for {sys_name}: {e}")


def collect_config_volumes(system_info):
    """
    Collects volume configuration information and posts it to Prometheus
    :param system_info: The JSON object of a storage_system
    """

    # Early exit if not a config collection interval
    if not should_collect_config_data():
        LOG.info(
            "Skipping config_volumes collection - not a scheduled interval (collected every 15 minutes)"
        )
        return

    try:
        # Set controller for consistent selection within this collection session
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()
        json_body = []

        # Get volume configuration data from the API
        volumes_response = _object_rows(
            get_json(session, f"{get_controller('sys')}/{sys_id}/volumes"), "volumes"
        )

        # Use mega-cache for host mapping resolution (consistent with config collection timing)
        # Build volumeRef -> [host_names] mapping from mega-cache
        volume_to_hosts = {}

        # Use _MAPPABLE_OBJECTS_CACHE and _HOSTS_CACHE populated by config collection
        for volume_ref, volume_obj in _MAPPABLE_OBJECTS_CACHE.items():
            list_of_mappings = volume_obj.get("listOfMappings", [])
            for mapping in list_of_mappings:
                map_ref = mapping.get("mapRef")
                if map_ref and map_ref in _HOSTS_CACHE:
                    # _HOSTS_CACHE now contains lists of hosts per cluster
                    host_list = _HOSTS_CACHE[map_ref]
                    if volume_ref not in volume_to_hosts:
                        volume_to_hosts[volume_ref] = []
                    # Add all hosts in the cluster to this volume
                    for host_info in host_list:
                        host_name = host_info.get("name", "unknown")
                        if (
                            host_name not in volume_to_hosts[volume_ref]
                        ):  # Avoid duplicates
                            volume_to_hosts[volume_ref].append(host_name)

        try:
            snapshot_groups_response = get_json(
                session, f"{get_controller('sys')}/{sys_id}/snapshot-groups"
            )
            repository_capacity = sum(
                float(g.get("repositoryCapacity", 0))
                for g in snapshot_groups_response
                if isinstance(g, dict)
            )
        except Exception as e:
            LOG.error(f"Failed to fetch snapshot-groups: {e}")
            repository_capacity = 0.0

        try:
            snapshot_images_response = get_json(
                session, f"{get_controller('sys')}/{sys_id}/snapshot-images"
            )
            snapshot_count = (
                len([x for x in snapshot_images_response if isinstance(x, dict)])
                if isinstance(snapshot_images_response, list)
                else 0
            )
        except Exception as e:
            LOG.error(f"Failed to fetch snapshot-images: {e}")
            snapshot_count = 0

        LOG.debug(
            f"Retrieved {len(volumes_response)} volume configurations, {snapshot_count} snapshot images, capacity {repository_capacity}"
        )
        LOG.debug(
            f"Using cached data: {len(_HOSTS_CACHE)} hosts, {len(_MAPPABLE_OBJECTS_CACHE)} mappable objects"
        )

        volume_count = 0

        for volume in volumes_response:
            # Skip snapshot repository volumes
            if volume.get("name", "").startswith("repos_"):
                LOG.debug(f"Skipping repository volume config {volume.get('name')}")
                continue

            volume_count += 1

            # Add computed host mapping fields to the volume object
            volume_ref = volume.get("volumeRef")
            if volume_ref and volume_ref in volume_to_hosts:
                host_names = volume_to_hosts[volume_ref]
                volume["mapped_host_names"] = ",".join(host_names)
                volume["mapped_host_count"] = len(host_names)
            else:
                volume["mapped_host_names"] = ""  # Empty string for unmapped volumes
                volume["mapped_host_count"] = 0

            # Flatten listOfMappings (take first mapping if multiple exist)
            mappings = volume.get("listOfMappings", [])
            if mappings and len(mappings) > 0:
                first_mapping = mappings[0]
                volume["listOfMappings_lunMappingRef"] = first_mapping.get(
                    "lunMappingRef", "unknown"
                )
                volume["listOfMappings_lun"] = first_mapping.get("lun", 0)
                volume["listOfMappings_ssid"] = first_mapping.get("ssid", 0)
            else:
                volume["listOfMappings_lunMappingRef"] = "unmapped"
                volume["listOfMappings_lun"] = 0
                volume["listOfMappings_ssid"] = 0

            # Apply mapping and coerce
            volume_mapped = apply_mapping(volume, CONFIG_VOLUMES_MAPPING)
            config_fields = volume_mapped

            vol_config_item = {
                "measurement": "config_volumes",
                "tags": {
                    "sys_id": sys_id,
                    "sys_name": sys_name,
                    "wwn": str(volume_mapped.get("wwn", "unknown")),
                    "label": str(volume_mapped.get("label", "unknown")),
                    "volume_ref": str(volume_mapped.get("volume_ref", "unknown")),
                    "volume_name": str(volume_mapped.get("volume_name", "unknown")),
                    "id": str(volume_mapped.get("id", "unknown")),
                    "volume_group_ref": str(
                        volume_mapped.get("volume_group_ref", "unknown")
                    ),
                    "raid_level": str(volume_mapped.get("raid_level", "unknown")),
                    "status": str(volume_mapped.get("status", "unknown")),
                    "is_disk_pool": str(volume_mapped.get("is_disk_pool", "unknown")),
                    "metadata": str(volume_mapped.get("metadata", "")),
                },
                "fields": config_fields,
            }

            if not CMD.include or vol_config_item.get("measurement") in CMD.include:
                if PROMETHEUS_AVAILABLE and "config_volumes" in exporter.metrics:
                    try:
                        exporter.metrics["config_volumes"]["info"].labels(
                            **vol_config_item["tags"]
                        ).set(1.0)

                        prom_tags = {
                            k: v
                            for k, v in vol_config_item["tags"].items()
                            if k
                            in [
                                "sys_id",
                                "sys_name",
                                "volume_ref",
                                "label",
                                "volume_name",
                                "volume_group_ref",
                            ]
                        }
                        if (
                            "capacity" in vol_config_item["fields"]
                            and vol_config_item["fields"]["capacity"] is not None
                        ):
                            exporter.metrics["config_volumes"]["capacity_bytes"].labels(
                                **prom_tags
                            ).set(float(vol_config_item["fields"]["capacity"]))
                        if (
                            "total_size_in_bytes" in vol_config_item["fields"]
                            and vol_config_item["fields"]["total_size_in_bytes"]
                            is not None
                        ):
                            exporter.metrics["config_volumes"][
                                "total_size_bytes"
                            ].labels(**prom_tags).set(
                                float(vol_config_item["fields"]["total_size_in_bytes"])
                            )
                    except Exception as e:
                        LOG.error(f"Prometheus label error: {e}")
                json_body.append(vol_config_item)
                LOG.debug(
                    f"Added config_volumes measurement for volume {volume.get('name', 'unknown')}"
                )
            else:
                LOG.debug(
                    "Skipped config_volumes measurement (not in --include filter)"
                )

        # Add aggregate summary metric
        if not CMD.include or "config_volumes_summary" in CMD.include:
            summary_item = {
                "measurement": "config_volumes_summary",
                "tags": {"sys_id": sys_id, "sys_name": sys_name},
                "fields": {
                    "volume_count": volume_count,
                    "snapshot_count": snapshot_count,
                    "repository_capacity": float(repository_capacity),
                },
            }
            json_body.append(summary_item)
            LOG.debug("Added config_volumes_summary measurement")

        LOG.debug(
            f"collect_config_volumes: Prepared {len(json_body)} measurements for Prometheus"
        )

        # Add per-snapshot repository stats
        if not CMD.include or "config_repositories" in CMD.include:
            vol_ref_to_name = {
                str(v.get("volumeRef", "")): v.get("name", "unknown")
                for v in volumes_response
                if isinstance(v, dict)
            }
            if (
                "snapshot_images_response" in locals()
                and snapshot_images_response
                and isinstance(snapshot_images_response, list)
            ):
                for pit in snapshot_images_response:
                    if not isinstance(pit, dict):
                        continue

                    pit_capacity = float(pit.get("pitCapacity", 0))
                    repo_pct = float(pit.get("repositoryCapacityUtilization", 0))
                    # Stranded capacity logic based on capacity vs utilization
                    stranded_capacity = (repo_pct / 100.0) * pit_capacity
                    base_vol = str(pit.get("baseVol", "unknown"))
                    vol_name = vol_ref_to_name.get(base_vol, "unknown")

                    repo_item = {
                        "measurement": "config_repositories",
                        "tags": {
                            "sys_id": sys_id,
                            "sys_name": sys_name,
                            "pit_id": str(pit.get("id", "unknown")),
                            "pitGroupRef": str(pit.get("pitGroupRef", "unknown")),
                            "baseVol": base_vol,
                            "baseVol_name": vol_name,
                        },
                        "fields": {
                            "pit_capacity": float(pit_capacity),
                            "repository_utilization_pct": float(repo_pct),
                            "stranded_capacity": float(stranded_capacity),
                            "active_cow": bool(pit.get("activeCOW", False)),
                        },
                    }
                    if not CMD.include or "config_repositories" in CMD.include:
                        json_body.append(repo_item)
                repo_count = len(
                    [x for x in snapshot_images_response if isinstance(x, dict)]
                )
                LOG.debug(f"Added {repo_count} config_repositories measurements")

    except (
        requests.RequestException,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ) as exc:
        LOG.warning("Could not collect volume configuration for %s: %s", sys_name, exc)
    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


@exporter.timed("config_pools")
def collect_config_storage_pools(system_info):
    """
    Collects storage pool configuration information and posts it to Prometheus
    :param system_info: The JSON object of a storage_system
    """

    # Early exit if not a config collection interval
    if not should_collect_config_data():
        LOG.info(
            "Skipping config_storage_pools collection - not a scheduled interval (collected every 15 minutes)"
        )
        return
    try:
        # Set controller for consistent selection within this collection session
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()

        sys_id = system_info.get("wwn", system_info.get("id", "unknown"))
        sys_name = system_info.get("name", "unknown")

        # Get storage pool configuration data from the API
        storage_pools_response = get_json(
            session, f"{get_controller('sys')}/{sys_id}/storage-pools"
        )

        LOG.debug(
            f"Retrieved {len(storage_pools_response)} storage pool configurations"
        )

        for pool in storage_pools_response:
            # Apply mappings
            prom_metrics = apply_mapping(pool, CONFIG_STORAGE_POOLS_MAPPING)

            # extract all string/label fields for labels mapping
            extracted_labels = {
                "sys_id": sys_id,
                "sys_name": sys_name,
                "volume_group_ref": prom_metrics.pop("volume_group_ref", "unknown"),
                "id": str(prom_metrics.pop("id", "unknown")),
                "label": str(prom_metrics.pop("label", "unknown")),
                "pool_name": str(prom_metrics.pop("pool_name", "unknown")),
                "raid_level": str(prom_metrics.pop("raid_level", "unknown")),
                "state": str(prom_metrics.pop("state", "unknown")),
                "drive_media_type": str(
                    prom_metrics.pop("drive_media_type", "unknown")
                ),
            }

            # other info labels from the mapping mapped directly to string variables
            for extra_label in [
                "wwn",
                "has_tray_loss_protection",
                "is_spindle_speed_match",
                "spindle_speed",
                "is_inaccessible",
                "security_type",
                "has_drawer_loss_protection",
                "is_protection_information_capable",
                "drive_physical_type",
                "drive_block_format",
                "reserved_space_allocated_bytes",
                "security_level",
                "is_dulbe_enabled",
                "sector_size_bytes_supported",
                "sector_size_recommended_bytes",
            ]:
                val = prom_metrics.pop(extra_label, None)
                if val is not None:
                    extracted_labels[extra_label] = (
                        str(val).lower() if isinstance(val, bool) else str(val)
                    )

            # Generate the info metric
            info_labels = {
                k: extracted_labels[k]
                for k in PROMETHEUS_METRICS_CONFIG["config_storage_pools"]["info"][
                    "labels"
                ]
                if k in extracted_labels
            }

            # The remaining label values could technically be logged if we updated mapping file to contain them
            # For now, append them to prometheus config if needed, otherwise just set info:
            exporter.metrics["config_storage_pools"]["info"].labels(**info_labels).set(
                1.0
            )

            # The keys left in prom_metrics are the float-like config values (used_space_bytes, total_raided_space_bytes, free_space_bytes)
            for metric_key, val in prom_metrics.items():
                if (
                    metric_key in exporter.metrics["config_storage_pools"]
                    and val is not None
                ):
                    metric_labels = {
                        k: extracted_labels[k]
                        for k in PROMETHEUS_METRICS_CONFIG["config_storage_pools"][
                            metric_key
                        ]["labels"]
                        if k in extracted_labels
                    }
                    exporter.metrics["config_storage_pools"][metric_key].labels(
                        **metric_labels
                    ).set(float(val))

    except Exception as e:
        LOG.error(
            f"Error when attempting to post storage pool configuration for {system_info.get('name')}/{system_info.get('wwn')}: {e}"
        )

    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


@exporter.timed("config_hosts")
def collect_config_hosts(system_info):
    """
    Collects host and host-group configuration information and posts it to Prometheus
    :param system_info: The JSON object of a storage_system
    """

    # Early exit if not a config collection interval
    if not should_collect_config_data():
        LOG.info(
            "Skipping config_hosts collection - not a scheduled interval (collected every 15 minutes)"
        )
        return

    try:
        # Set controller for consistent selection within this collection session
        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()
        json_body = []

        sys_id = system_info.get(
            "wwn", system_info.get("chassisSerialNumber", system_info.get("id", "1"))
        )
        sys_name = system_info.get("name", "unknown")

        # 1. Collect Host Groups
        try:
            host_groups_response = get_json(
                session, f"{get_controller('sys')}/{sys_id}/host-groups"
            )
            LOG.debug(
                f"Retrieved {len(host_groups_response)} host-group configurations"
            )

            for hg in host_groups_response:
                hg_mapped = apply_mapping(hg, HOST_GROUPS_MAPPING)

                # Split tags vs fields based on the coerion_func logic
                config_fields = hg_mapped

                hg_item = {
                    "measurement": "config_host_groups",
                    "tags": {
                        "sys_id": sys_id,
                        "sys_name": sys_name,
                        "id": str(hg_mapped.get("id", "unknown")),
                        "cluster_ref": str(hg_mapped.get("cluster_ref", "none")),
                        "label": str(hg_mapped.get("label", "unknown")),
                        "name": str(hg_mapped.get("name", "unknown")),
                    },
                    "fields": config_fields,
                }

                if not CMD.include or hg_item["measurement"] in CMD.include:
                    if (
                        PROMETHEUS_AVAILABLE
                        and "config_host_groups" in exporter.metrics
                    ):
                        try:
                            exporter.metrics["config_host_groups"]["info"].labels(
                                **hg_item["tags"]
                            ).set(1.0)
                        except Exception as e:
                            LOG.error(f"Prometheus label error: {e}")
                    json_body.append(hg_item)

        except Exception as e:
            LOG.warning(f"Could not retrieve host-groups configurations: {e}")

        # 2. Collect Hosts
        try:
            hosts_response = get_json(
                session, f"{get_controller('sys')}/{sys_id}/hosts"
            )
            LOG.debug(f"Retrieved {len(hosts_response)} host configurations")

            for host in hosts_response:
                ports = host.get("ports", [])
                host_side_ports = host.get("hostSidePorts", [])
                initiators = host.get("initiators", [])

                # Semicolon-delimited combinations for nested arrays
                ports_host_port_ref = ";".join(
                    [str(p.get("hostPortRef", "")) for p in ports if "hostPortRef" in p]
                )
                port_1_name = ";".join(
                    [
                        str(p.get("hostPortName", ""))
                        for p in ports
                        if "hostPortName" in p
                    ]
                )
                is_port_1_inactive = ";".join(
                    [
                        str(p.get("portInactive", ""))
                        for p in ports
                        if "portInactive" in p
                    ]
                )
                port_1_id = ";".join([str(p.get("id", "")) for p in ports if "id" in p])

                host_side_ports_1_id = ";".join(
                    [str(p.get("id", "")) for p in host_side_ports if "id" in p]
                )
                host_side_ports_1_name = ";".join(
                    [str(p.get("name", "")) for p in host_side_ports if "name" in p]
                )

                host_mapped = apply_mapping(host, HOSTS_MAPPING)

                host_mapped["ports_host_port_ref"] = ports_host_port_ref
                host_mapped["port_names"] = port_1_name
                host_mapped["is_ports_inactive"] = is_port_1_inactive
                host_mapped["port_ids"] = port_1_id
                host_mapped["host_side_ports_ids"] = host_side_ports_1_id
                host_mapped["host_side_ports_names"] = host_side_ports_1_name
                host_mapped["initiator_count"] = len(initiators) + len(ports)
                host_mapped["host_side_port_count"] = len(host_side_ports)

                # Apply field coercion to ensure proper types
                config_fields = host_mapped

                host_item = {
                    "measurement": "config_hosts",
                    "tags": {
                        "sys_id": sys_id,
                        "sys_name": sys_name,
                        "id": str(host_mapped.get("id", "unknown")),
                        "host_ref": str(host_mapped.get("host_ref", "unknown")),
                        "host_name": str(host_mapped.get("host_name", "unknown")),
                        "label": str(host_mapped.get("label", "unknown")),
                        "host_type_index": str(
                            host_mapped.get("host_type_index", "unknown")
                        ),
                        "cluster_ref": str(host_mapped.get("cluster_ref", "none")),
                    },
                    "fields": config_fields,
                }

                if not CMD.include or host_item["measurement"] in CMD.include:
                    if PROMETHEUS_AVAILABLE and "config_hosts" in exporter.metrics:
                        try:
                            exporter.metrics["config_hosts"]["info"].labels(
                                **host_item["tags"]
                            ).set(1.0)
                        except Exception as e:
                            LOG.error(f"Prometheus label error: {e}")
                    json_body.append(host_item)
                    LOG.debug(
                        f"Added config_hosts measurement for host {host.get('name', 'unknown')}"
                    )

            LOG.debug(f"Populated _HOSTS_CACHE with {len(_HOSTS_CACHE)} hosts")

        except Exception as e:
            LOG.warning(f"Could not retrieve hosts configurations: {e}")

    except RuntimeError:
        LOG.error(
            f"Error when attempting to post host configuration for {system_info['name']}/{system_info['wwn']}"
        )

    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


@exporter.timed("flashcache_stats")
def collect_flashcache_stats(system_info):
    """
    Collects Flash Cache stats and posts them to and Prometheus.
    """
    if CMD.include and "flashcache" not in CMD.include:
        return

    # Set controller for consistent selection within this collection session
    if len(CMD.api) > 1:
        set_current_controller_index(random.randrange(0, 2))

    sys_id = system_info.get("wwn", system_info.get("id"))
    sys_name = system_info["name"]

    try:
        session = get_session()

        # 1. Obtain Flash Cache Metadata
        fc_url = f"{get_controller('sys')}/{sys_id}/flash-cache"
        try:
            fc_raw_resp = session.get(fc_url)
            if fc_raw_resp.status_code == 404:
                # System doesn't have Flash Cache endpoints (e.g., all-SSD)
                if PROMETHEUS_AVAILABLE and "flashcache" in exporter.metrics:
                    exporter.metrics["flashcache"]["components"].labels(
                        sys_id=sys_id,
                        sys_name=sys_name,
                        flash_cache_id="none",
                        flash_cache_name="none",
                        metric="status",
                    ).set(0.0)
                return
            fc_resp = decode_json(fc_raw_resp)
        except Exception as e:
            LOG.warning(f"Failed to retrieve Flash Cache metadata: {e}")
            return

        if (
            not fc_resp
            or not isinstance(fc_resp, dict)
            or "flashCacheRef" not in fc_resp
        ):
            # Flash Cache does not exist
            return

        fc_id = fc_resp.get("flashCacheRef")
        fc_name = fc_resp.get("flashCacheBase", {}).get("label", "Unknown")
        cached_volumes = len(fc_resp.get("cachedVolumes", []))
        cache_drives = len(fc_resp.get("driveRefs", []))

        # 2. Collect Performance Stats (SYMbol API)
        stats_url = f"{get_controller('sys')}/{sys_id}/symbol/getFlashCacheStatistics?verboseErrorResponse=true&controller=auto"
        try:
            stats_resp = decode_json(
                session.post(
                    stats_url,
                    json=fc_id,
                    headers={"Content-Type": "application/json;charset=utf-8"},
                )
            )
        except Exception as e:
            LOG.warning(f"Failed to POST to getFlashCacheStatistics: {e}")
            return

        if (
            stats_resp.get("returnCode") != "ok"
            or "flashCacheStatistics" not in stats_resp
        ):
            LOG.warning(
                f"Failed to get Flash Cache statistics (returnCode={stats_resp.get('returnCode')})"
            )
            return

        api_stats = stats_resp["flashCacheStatistics"]
        current_ts = float(api_stats.get("timestamp", time.time()))

        # Extract current raw values (counters + gauges)
        current_values = {"timestamp": current_ts}

        for p in FLASHCACHE_REALTIME_COUNTERS + FLASHCACHE_REALTIME_GAUGES:
            # Only exact params
            if p not in ["cached_volumes_count", "cache_drive_count"]:
                val = api_stats.get(p, 0)
                current_values[p] = float(val) if val is not None else 0.0

        # Get previous stats
        prev_stats = _FLASHCACHE_STATS_CACHE.get(sys_id)

        # Store for next run
        _FLASHCACHE_STATS_CACHE[sys_id] = current_values

        # On first run, we skip deltas for counter-based metrics.
        if not prev_stats:
            LOG.debug(f"First run for Flash Cache on {sys_name}, initializing cache")
            return

        dt = current_values["timestamp"] - prev_stats["timestamp"]
        if dt <= 0:
            dt = 1

        fields: dict = {
            "cached_volumes_count": float(cached_volumes),
            "cache_drive_count": float(cache_drives),
        }

        # Process Gauges
        for p in FLASHCACHE_REALTIME_GAUGES:
            if p not in ["cached_volumes_count", "cache_drive_count"]:
                fields[p] = current_values[p]

        # Process Counters and calc delta
        valid_deltas = True
        for p in FLASHCACHE_REALTIME_COUNTERS:
            if current_values[p] < prev_stats[p]:
                # Counter reset
                valid_deltas = False
                break
            fields[p] = current_values[p] - prev_stats[p]

        if not valid_deltas:
            LOG.debug(
                f"Counter reset detected for Flash Cache on {sys_name}, skipping delta calculations"
            )
            return

        # Coerce values to int per requirements
        tags = {
            "sys_id": sys_id,
            "sys_name": sys_name,
            "flash_cache_id": fc_id,
            "flash_cache_name": fc_name,
        }

        if getattr(CMD, "showFlashCache", False):
            LOG.info(f"Flash Cache [{fc_id}] name: {fc_name}")
            LOG.info(f"Flash Cache Stats: {fields}")

        exporter.publish("flashcache", tags, fields)

    except Exception as e:
        LOG.error(
            f"Error collecting Flash Cache stats for {system_info['name']}/{sys_id}: {e}"
        )

    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


@exporter.timed("controller_metrics")
def collect_controller_metrics(system_info, live_stats_snapshot=_UNFETCHED):
    """
    Collects controller performance metrics from both controllers
    :param system_info: The JSON object of a storage_system
    """
    # Set controller for consistent selection within this collection session
    if len(CMD.api) > 1:
        set_current_controller_index(random.randrange(0, 2))

    try:
        json_body = []

        try:
            if live_stats_snapshot is _UNFETCHED:
                live_stats_snapshot = _get_live_statistics_snapshot(
                    get_session(), sys_id
                )

            controller_stats_list = _extract_live_stats_section(
                live_stats_snapshot, "controllerStats"
            )

            if not controller_stats_list:
                LOG.info("Live controller stats unavailable this iteration.")
            else:
                produced_points = 0
                current_ts = time.time()
                for controller_stats in _dict_rows(
                    controller_stats_list, "controller statistics"
                ):
                    global _CONTROLLER_ID_TYPE_WARNING_EMITTED

                    raw_controller_id = controller_stats.get("controllerId", "unknown")
                    if (
                        not isinstance(raw_controller_id, str)
                        and not _CONTROLLER_ID_TYPE_WARNING_EMITTED
                    ):
                        LOG.warning(
                            "controllerId arrived as %s; coercing to string to match schema",
                            type(raw_controller_id).__name__,
                        )
                        _CONTROLLER_ID_TYPE_WARNING_EMITTED = True

                    controller_id = _map_controller_id(raw_controller_id)
                    try:
                        current_values = _live_values(
                            controller_stats,
                            (
                                "readIopsTotal",
                                "writeIopsTotal",
                                "totalIopsServiced",
                                "readBytesTotal",
                                "writeBytesTotal",
                                "totalBytesServiced",
                                "cacheHitsBytesTotal",
                                "randomIosTotal",
                                "mirrorBytesTotal",
                                "fullStripeWritesBytes",
                                "raid0BytesTransferred",
                                "raid1BytesTransferred",
                                "raid5BytesTransferred",
                                "raid6BytesTransferred",
                                "ddpBytesTransferred",
                            ),
                            current_ts,
                        )
                        cpu_stats = controller_stats.get("cpuUtilizationStats", [])
                        if not isinstance(cpu_stats, list):
                            raise ValueError("Expected a list of CPU statistics")
                        cpu_rows = list(_dict_rows(cpu_stats, "CPU statistics"))
                        cpu_max = max(
                            (
                                float(item.get("maxCpuUtilization", 0))
                                for item in cpu_rows
                            ),
                            default=0.0,
                        )
                        cpu_sum = sum(
                            float(item.get("sumCpuUtilization", 0)) for item in cpu_rows
                        )
                        if not math.isfinite(cpu_max) or not math.isfinite(cpu_sum):
                            raise ValueError("Non-finite CPU statistics")
                        current_values.update(
                            cpuMax=cpu_max,
                            cpuSumTotal=cpu_sum,
                            cpuCoreCount=float(len(cpu_rows)),
                        )
                    except (TypeError, ValueError, OverflowError) as exc:
                        LOG.warning(
                            "Skipping invalid live statistics for controller %s: %s",
                            controller_id,
                            exc,
                        )
                        continue
                    cache_key = (sys_id, controller_id)
                    prev_stats = _CONTROLLER_STATS_CACHE.get(cache_key)
                    _CONTROLLER_STATS_CACHE[cache_key] = current_values

                    if not prev_stats:
                        continue

                    if (
                        current_values["readIopsTotal"] < prev_stats["readIopsTotal"]
                        or current_values["writeIopsTotal"]
                        < prev_stats["writeIopsTotal"]
                        or current_values["totalIopsServiced"]
                        < prev_stats["totalIopsServiced"]
                        or current_values["readBytesTotal"]
                        < prev_stats["readBytesTotal"]
                        or current_values["writeBytesTotal"]
                        < prev_stats["writeBytesTotal"]
                        or current_values["totalBytesServiced"]
                        < prev_stats["totalBytesServiced"]
                    ):
                        LOG.debug(
                            "Controller counter reset detected for controller %s",
                            controller_id,
                        )
                        continue

                    dt = current_values["timestamp"] - prev_stats["timestamp"]
                    if dt <= 0:
                        dt = 1

                    delta_read_iops_total = (
                        current_values["readIopsTotal"] - prev_stats["readIopsTotal"]
                    )
                    delta_write_iops_total = (
                        current_values["writeIopsTotal"] - prev_stats["writeIopsTotal"]
                    )
                    delta_total_iops = (
                        current_values["totalIopsServiced"]
                        - prev_stats["totalIopsServiced"]
                    )
                    delta_read_bytes = (
                        current_values["readBytesTotal"] - prev_stats["readBytesTotal"]
                    )
                    delta_write_bytes = (
                        current_values["writeBytesTotal"]
                        - prev_stats["writeBytesTotal"]
                    )
                    delta_total_bytes = (
                        current_values["totalBytesServiced"]
                        - prev_stats["totalBytesServiced"]
                    )
                    delta_cache_hit_bytes = (
                        current_values["cacheHitsBytesTotal"]
                        - prev_stats["cacheHitsBytesTotal"]
                    )
                    delta_random_ios = (
                        current_values["randomIosTotal"] - prev_stats["randomIosTotal"]
                    )
                    delta_mirror_bytes = (
                        current_values["mirrorBytesTotal"]
                        - prev_stats["mirrorBytesTotal"]
                    )
                    delta_fullstripe_bytes = (
                        current_values["fullStripeWritesBytes"]
                        - prev_stats["fullStripeWritesBytes"]
                    )
                    delta_raid0_bytes = (
                        current_values["raid0BytesTransferred"]
                        - prev_stats["raid0BytesTransferred"]
                    )
                    delta_raid1_bytes = (
                        current_values["raid1BytesTransferred"]
                        - prev_stats["raid1BytesTransferred"]
                    )
                    delta_raid5_bytes = (
                        current_values["raid5BytesTransferred"]
                        - prev_stats["raid5BytesTransferred"]
                    )
                    delta_raid6_bytes = (
                        current_values["raid6BytesTransferred"]
                        - prev_stats["raid6BytesTransferred"]
                    )
                    delta_ddp_bytes = (
                        current_values["ddpBytesTransferred"]
                        - prev_stats["ddpBytesTransferred"]
                    )

                    read_iops = delta_read_iops_total / dt
                    write_iops = delta_write_iops_total / dt
                    combined_iops = delta_total_iops / dt
                    other_iops = max(0.0, combined_iops - read_iops - write_iops)

                    read_throughput = delta_read_bytes / dt
                    write_throughput = delta_write_bytes / dt
                    combined_throughput = delta_total_bytes / dt

                    cache_hit_bytes_pct = (
                        (delta_cache_hit_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    random_ios_pct = (
                        (delta_random_ios / delta_total_iops * 100.0)
                        if delta_total_iops > 0
                        else 0
                    )
                    mirror_bytes_pct = (
                        (delta_mirror_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    fullstripe_bytes_pct = (
                        (delta_fullstripe_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    raid0_bytes_pct = (
                        (delta_raid0_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    raid1_bytes_pct = (
                        (delta_raid1_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    raid5_bytes_pct = (
                        (delta_raid5_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    raid6_bytes_pct = (
                        (delta_raid6_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )
                    ddp_bytes_pct = (
                        (delta_ddp_bytes / delta_total_bytes * 100.0)
                        if delta_total_bytes > 0
                        else 0
                    )

                    cpu_avg = 0.0
                    delta_cpu_sum = current_values["cpuSumTotal"] - prev_stats.get(
                        "cpuSumTotal", 0.0
                    )
                    cpu_cores = int(current_values.get("cpuCoreCount", 0))
                    if delta_cpu_sum >= 0 and cpu_cores > 0 and dt > 0:
                        cpu_avg = delta_cpu_sum / (cpu_cores * dt)

                    controller_fields = {
                        "readIOps": read_iops,
                        "writeIOps": write_iops,
                        "otherIOps": other_iops,
                        "combinedIOps": combined_iops,
                        "readThroughput": read_throughput,
                        "writeThroughput": write_throughput,
                        "combinedThroughput": combined_throughput,
                        "readOps": delta_read_iops_total,
                        "writeOps": delta_write_iops_total,
                        "readPhysicalIOps": read_iops,
                        "writePhysicalIOps": write_iops,
                        "cacheHitBytesPercent": cache_hit_bytes_pct,
                        "randomIosPercent": random_ios_pct,
                        "mirrorBytesPercent": mirror_bytes_pct,
                        "fullStripeWritesBytesPercent": fullstripe_bytes_pct,
                        "maxCpuUtilization": current_values["cpuMax"],
                        "cpuAvgUtilization": cpu_avg,
                        "raid0BytesPercent": raid0_bytes_pct,
                        "raid1BytesPercent": raid1_bytes_pct,
                        "raid5BytesPercent": raid5_bytes_pct,
                        "raid6BytesPercent": raid6_bytes_pct,
                        "ddpBytesPercent": ddp_bytes_pct,
                        "controllerId": controller_id,
                    }
                    tags = {
                        "sys_id": sys_id,
                        "sys_name": sys_name,
                        "controller_id": controller_id,
                    }
                    controller_item = {
                        "measurement": "controllers",
                        "tags": tags,
                        "fields": controller_fields,
                    }

                    if CMD.showControllerMetrics:
                        LOG.info("Controller payload: %s", controller_item)

                    if not CMD.include or controller_item["measurement"] in CMD.include:
                        json_body.append(controller_item)
                        exporter.publish(
                            controller_item["measurement"],
                            controller_item["tags"],
                            controller_item["fields"],
                        )
                        produced_points += 1

                if produced_points == 0:
                    LOG.info(
                        "No live controller deltas produced this iteration (first run or counter reset)"
                    )

        except Exception as e:
            LOG.warning(f"Could not retrieve controller statistics: {e}")
            return

        LOG.debug(f"collect_controller_metrics: Prepared {len(json_body)} measurements")
        write_to_outputs(json_body, "controller metrics")

    except Exception as e:
        LOG.error(
            f"Error when attempting to collect controller metrics for {system_info['name']}/{system_info['wwn']}: {e}"
        )

    finally:
        # Reset controller selection for next collection session
        set_current_controller_index(None)


def order_sensor_response_list(sensors):
    if not isinstance(sensors, list):
        raise ValueError("Expected a list of thermal sensors")
    valid = []
    for sensor in _dict_rows(sensors, "thermal sensor"):
        if not isinstance(sensor.get("thermalSensorRef"), str):
            LOG.warning("Skipping thermal sensor without a reference")
            continue
        valid.append(sensor)
    return sorted(valid, key=lambda sensor: sensor["thermalSensorRef"])


#######################
# MAIN FUNCTIONS ######
#######################


def _collect_and_map_endpoint(
    session, sys_id, sys_name, measurement, metric_def, include_filter, prom_metrics
):
    _base_name, _desc, mapping, endpoint = metric_def
    if include_filter and measurement not in include_filter:
        return

    json_body = []
    try:
        url = f"{get_controller('sys')}/{sys_id}{endpoint}"
        result = get_json(session, url)

        if isinstance(result, dict):
            result = [result]
        elif not isinstance(result, list):
            result = []

        for item in result:
            try:
                flat_item = flatten_dict_one_level(item)
            except Exception as e:
                exporter.error_count.labels(
                    error_type="flattening", endpoint=measurement, system=sys_name
                ).inc()
                LOG.warning(f"Flattening failed in {measurement}: {e}")
                continue

            try:
                mapped_item = apply_mapping(flat_item, mapping)
            except Exception as e:
                exporter.error_count.labels(
                    error_type="mapping", endpoint=measurement, system=sys_name
                ).inc()
                LOG.warning(f"Mapping failed in {measurement}: {e}")
                continue

            tags = {"sys_id": sys_id, "sys_name": sys_name}

            # Ensure all registered tags are present; map missing ones to "None"
            for tag_k in extract_tag_keys(mapping):
                tags[tag_k] = "None"

            fields = {}
            for k, v in mapped_item.items():
                if k in extract_tag_keys(mapping):
                    tags[k] = str(v)
                else:
                    fields[k] = v

            if not fields:
                fields["status"] = 1.0

            config_item = {"measurement": measurement, "tags": tags, "fields": fields}
            json_body.append(config_item)

            if prom_metrics and measurement in prom_metrics:
                try:
                    prom_metrics[measurement]["info"].labels(**tags).set(1.0)
                    for field_k, field_v in fields.items():
                        if field_k != "status":
                            prom_key = f"{measurement}_{field_k}"
                            if prom_key in prom_metrics[measurement]:
                                prom_metrics[measurement][prom_key].labels(**tags).set(
                                    float(field_v) if field_v is not None else 0.0
                                )
                except Exception as e:
                    LOG.error(f"Prometheus label error for {measurement}: {e}")

            if prom_metrics:
                exporter.metric_count.labels(endpoint=measurement, system=sys_name).inc(
                    len(fields)
                )

    except Exception as e:
        exporter.error_count.labels(
            error_type="snapshot_endpoint", endpoint=measurement, system=sys_name
        ).inc()
        LOG.error(f"Error processing {measurement}: {e}")


@exporter.timed("config_snapshots")
def collect_config_snapshots_all(system_info):
    """
    Collects all snapshot-related configuration info
    """
    if not should_collect_config_data():
        LOG.info("Skipping snapshot config collection - not a scheduled interval")
        return

    LOG.info("Collecting snapshot configuration...")

    try:
        import random

        if len(CMD.api) > 1:
            set_current_controller_index(random.randrange(0, 2))

        session = get_session()
        sys_id = system_info.get(
            "wwn", system_info.get("chassisSerialNumber", system_info.get("id", "1"))
        )
        sys_name = system_info.get("name")

        prom_metrics = exporter.metrics if PROMETHEUS_AVAILABLE else None
        include_filter = CMD.include if hasattr(CMD, "include") and CMD.include else []

        for measurement, metric_def in SNAPSHOT_METRIC_DEFS.items():
            _collect_and_map_endpoint(
                session,
                sys_id,
                sys_name,
                measurement,
                metric_def,
                include_filter,
                prom_metrics,
            )

    finally:
        set_current_controller_index(None)


def _discover_system(session):
    root = get_controller("sys")
    try:
        system_info = get_json(session, f"{root}/1")
        return _normalize_system(system_info)
    except (requests.HTTPError, ValueError) as exc:
        LOG.warning(
            "Could not discover storage system at /1, trying the list endpoint: %s", exc
        )
        systems = get_json(session, root)
        if not isinstance(systems, list) or not systems:
            raise ValueError("Expected a non-empty list of storage systems") from exc
        return _normalize_system(systems[0])


def _normalize_system(system_info):
    if not isinstance(system_info, dict):
        raise ValueError("Expected a storage system object")
    system_id = next(
        (
            value
            for key in ("wwn", "id")
            if isinstance(value := system_info.get(key), str) and value.strip()
        ),
        None,
    )
    if system_id is None:
        raise ValueError("Storage system response is missing a WWN or ID")
    name = system_info.get("name")
    if not isinstance(name, str) or not name.strip():
        name = "unknown"
    return {**system_info, "wwn": system_id, "name": name}


if __name__ == "__main__":
    executor = concurrent.futures.ThreadPoolExecutor(NUMBER_OF_THREADS)

    SESSION = get_session()
    loopIteration = 1

    if not PROMETHEUS_AVAILABLE:
        LOG.error(
            "Prometheus client library not available. Install with: pip install prometheus-client"
        )
        sys.exit(1)

    from host_metrics import HostPerformanceMetrics
    from transport_metrics import TransportMetrics

    LOG.info("Setting up Prometheus metrics server on port %s", CMD.prometheus_port)
    transport_metrics = TransportMetrics()
    host_performance_metrics = HostPerformanceMetrics(
        statistics_fetch_time=max(300, CMD.intervalTime)
    )
    exporter.configure((transport_metrics, host_performance_metrics))
    exporter.start(CMD.prometheus_port, debug=CMD.debug)

    LOG.info("=== Metrics Source Strategy ===")
    LOG.info("volumes: live-statistics counter deltas (first iteration skipped)")
    LOG.info("controllers: live-statistics counter deltas (first iteration skipped)")
    LOG.info("interfaces: live-statistics counter deltas (first iteration skipped)")
    LOG.info("disks: analyzed drive statistics (array-calculated rates and averages)")
    LOG.info("===============================")

    sys_id = "unknown"
    sys_name = "unknown"
    last_identity = None
    next_config_at = None
    status_gauge = exporter.metrics["system_status"]["epa_status"]

    checksums = {}
    iteration_count = 0
    while True:
        iteration_count += 1

        # Check iteration limit for lab testing
        if CMD.max_iterations > 0 and iteration_count > CMD.max_iterations:
            LOG.info(
                f"Reached maximum iterations limit ({CMD.max_iterations}), exiting..."
            )
            break

        time_start = time.monotonic()
        try:
            system_info = _discover_system(SESSION)
        except (requests.RequestException, ValueError) as exc:
            LOG.warning("Unable to discover the storage system: %s", exc)
            if last_identity is not None:
                status_gauge.labels(*last_identity, "collector").set(0.0)
                for snapshot_metrics in (transport_metrics, host_performance_metrics):
                    snapshot_metrics.clear(last_identity[0])
        else:
            sys_id, sys_name = system_info["wwn"], system_info["name"]
            identity = (sys_id, sys_name)
            if last_identity is not None and identity != last_identity:
                status_gauge.remove(*last_identity, "collector")
                for snapshot_metrics in (transport_metrics, host_performance_metrics):
                    snapshot_metrics.clear(last_identity[0])
                next_config_at = None
            last_identity = identity
            status_gauge.labels(*identity, "collector").set(1.0)
            if CMD.showStorageNames:
                LOG.info(sys_name)

            _CONFIG_COLLECTION_DUE = (
                next_config_at is None or time_start >= next_config_at
            )
            if _CONFIG_COLLECTION_DUE:
                next_config_at = time_start + CONFIG_COLLECTION_INTERVAL_MINUTES * 60

            # Always populate mappable objects mega-cache (required for performance host mapping)
            # This runs regardless of --include filters since volume/mapping correlation is needed
            # for performance data even when config measurements aren't being collected
            populate_hosts_cache(system_info)
            populate_mappable_objects_cache(system_info)

            # Fetch one live snapshot for both volumes and controllers per cycle.
            live_stats_snapshot = None
            if not CMD.include or {"volumes", "interface", "controllers"}.intersection(
                CMD.include
            ):
                live_stats_snapshot = _get_live_statistics_snapshot(SESSION, sys_id)

            # Conditionally collect measurements based on --include filter
            if hasattr(CMD, "include") and CMD.include:
                LOG.info(
                    f"Starting selective collection for measurements: {', '.join(CMD.include)}"
                )
                # Only run functions whose measurements are included
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_flashcache_stats"]
                ):
                    LOG.info("Collecting Flash Cache statistics...")
                    collect_flashcache_stats(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_storage_metrics"]
                ):
                    LOG.info(
                        "Collecting storage metrics (disks, interface, volumes)..."
                    )
                    collect_storage_metrics(
                        system_info, live_stats_snapshot=live_stats_snapshot
                    )

                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_controller_metrics"]
                ):
                    LOG.info("Collecting controller metrics...")
                    collect_controller_metrics(
                        system_info, live_stats_snapshot=live_stats_snapshot
                    )
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_transport_metrics"]
                ):
                    LOG.info("Collecting transport metrics...")
                    collect_transport_metrics(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_host_performance_metrics"]
                ):
                    LOG.info("Collecting host performance metrics...")
                    collect_host_performance_metrics(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_symbol_stats"]
                ):
                    LOG.info("Collecting power and temperature data...")
                    collect_symbol_stats(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_system_state"]
                ):
                    LOG.info("Collecting system state and failure information...")
                    if "failures" in CMD.include:
                        collect_system_failures(system_info, checksums)
                    if "interface_alerts" in CMD.include:
                        collect_interface_alerts(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_storage_pools"]
                ):
                    LOG.info("Collecting storage pool configuration...")
                    collect_config_storage_pools(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_volume_mappings"]
                ):
                    LOG.info("Collecting volume mappings...")
                    collect_config_volume_mappings(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_volumes"]
                ):
                    LOG.info("Collecting volume configuration...")
                    collect_config_volumes(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_hosts"]
                ):
                    LOG.info("Collecting host configuration...")
                    collect_config_hosts(system_info)
                if "config_interfaces" in CMD.include:
                    LOG.info("Collecting interface configuration...")
                    collect_config_interfaces(system_info)
                if "config_controllers" in CMD.include:
                    LOG.info("Collecting controller configuration...")
                    collect_config_controllers(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_drives"]
                ):
                    LOG.info("Collecting drive configuration...")
                    collect_config_drives(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_workloads"]
                ):
                    LOG.info("Collecting workload configuration...")
                    collect_config_workloads(system_info)
                if "config_system" in CMD.include or any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS.get("collect_config_system", [])
                ):
                    LOG.info("Collecting system configuration...")
                    collect_config_system(system_info)
                if any(
                    m in CMD.include
                    for m in FUNCTION_MEASUREMENTS["collect_config_snapshots_all"]
                ):
                    collect_config_snapshots_all(system_info)
            else:
                # Default: collect all measurements
                LOG.info("Starting full collection cycle for all measurements...")
                collect_transport_metrics(system_info)
                collect_host_performance_metrics(system_info)
                LOG.info("Collecting storage metrics (disks, interface, volumes)...")
                collect_storage_metrics(
                    system_info, live_stats_snapshot=live_stats_snapshot
                )

                LOG.info("Collecting Flash Cache statistics...")
                collect_flashcache_stats(system_info)

                LOG.info("Collecting controller metrics...")
                collect_controller_metrics(
                    system_info, live_stats_snapshot=live_stats_snapshot
                )
                LOG.info("Collecting power and temperature data...")
                collect_symbol_stats(system_info)
                LOG.info("Collecting system state and failure information...")
                collect_system_failures(system_info, checksums)
                collect_interface_alerts(system_info)
                LOG.info("Collecting storage pool configuration...")
                collect_config_storage_pools(system_info)
                LOG.info("Collecting volume mappings...")
                collect_config_volume_mappings(system_info)
                LOG.info("Collecting volume configuration...")
                collect_config_volumes(system_info)
                LOG.info("Collecting host configuration...")
                collect_config_hosts(system_info)
                LOG.info("Collecting interface configuration...")
                collect_config_interfaces(system_info)
                LOG.info("Collecting controller configuration...")
                collect_config_controllers(system_info)
                LOG.info("Collecting drive configuration...")
                collect_config_drives(system_info)
                LOG.info("Collecting workload configuration...")
                collect_config_workloads(system_info)
                LOG.info("Collecting system configuration...")
                collect_config_system(system_info)
                collect_config_snapshots_all(system_info)

            LOG.info(f"Collection cycle completed for system '{sys_name}' ({sys_id})")

        time_difference = time.monotonic() - time_start
        if CMD.showIteration:
            LOG.info(
                f"Time interval: {CMD.intervalTime:07.4f} Time to collect and send: {time_difference:07.4f} Iteration: {loopIteration:00.0f}"
            )
            loopIteration += 1

        wait_time = CMD.intervalTime - time_difference
        if CMD.intervalTime < time_difference:
            LOG.error(
                f"The interval specified is not long enough. Time used: {time_difference:07.4f} Time interval specified: {CMD.intervalTime:07.4f}"
            )
            wait_time = time_difference

        time.sleep(wait_time)

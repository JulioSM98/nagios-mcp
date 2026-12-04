"""
History tools backed by Nagios Core `archivejson.cgi`.

They read the Nagios event logs (current + rotated archives), so they return
*event* history: alerts, state changes, notifications and availability. They
do NOT return metric time series (perf_data history); that needs a separate
store such as PNP4Nagios / Graphite / InfluxDB.

Notes about archivejson.cgi:
- `starttime` and `endtime` are mandatory. Relative values such as
  `endtime=0` / `endtime=-0` are silently dropped by Nagios (the query then
  returns nothing), so absolute epoch seconds are always sent.
- Lists are returned oldest first; to return the *most recent* N entries the
  matching count query is used to compute the `start` offset.
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .utils import make_request

ARCHIVE_CGI = "archivejson.cgi"
ARCHIVE_TIMEOUT = 60  # archive queries scan log files; they can be slow

HOST_STATES = {"up", "down", "unreachable"}
SERVICE_STATES = {"ok", "warning", "critical", "unknown"}
STATE_TYPES = {"hard", "soft"}
AVAILABILITY_OBJECT_TYPES = {"hosts", "hostgroups", "services", "servicegroups"}

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000


# -----------------------------------------------------------------------------
#                                  HELPERS
# -----------------------------------------------------------------------------


def _parse_time(value) -> int:
    """Accept epoch seconds (int/str) or an ISO 8601 string. Naive ISO = UTC."""
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _time_range(
    hours_back: Optional[float],
    start_time=None,
    end_time=None,
    default_hours: float = 24,
) -> Tuple[int, int]:
    end = _parse_time(end_time) if end_time is not None else int(
        datetime.now(timezone.utc).timestamp()
    )
    if start_time is not None:
        start = _parse_time(start_time)
    else:
        hours = float(hours_back) if hours_back else default_hours
        start = end - int(hours * 3600)
    if start >= end:
        raise ValueError("start_time must be earlier than end_time")
    return start, end


def _iso(ms) -> Optional[str]:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _range_info(start: int, end: int) -> Dict:
    return {"start": _iso(start * 1000), "end": _iso(end * 1000)}


def _clamp_limit(limit) -> int:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(limit, MAX_LIMIT))


def _clean_entry(entry: Dict) -> Dict:
    """Replace the epoch-ms timestamp with a readable UTC time, drop noise."""
    out = {"time": _iso(entry.get("timestamp"))}
    for k, v in entry.items():
        if k in ("timestamp",):
            continue
        if v in ("", None):
            continue
        out[k] = v
    return out


def _split_states(states: Optional[List[str]]) -> Tuple[List[str], List[str]]:
    if not states:
        return [], []
    states = [s.lower() for s in states]
    unknown = [s for s in states if s not in HOST_STATES | SERVICE_STATES]
    if unknown:
        raise ValueError(
            f"Invalid states {unknown}. Valid host states: {sorted(HOST_STATES)}; "
            f"valid service states: {sorted(SERVICE_STATES)}"
        )
    return (
        [s for s in states if s in HOST_STATES],
        [s for s in states if s in SERVICE_STATES],
    )


def _validate_state_types(state_types: Optional[List[str]]) -> Optional[str]:
    if not state_types:
        return None
    state_types = [s.lower() for s in state_types]
    bad = [s for s in state_types if s not in STATE_TYPES]
    if bad:
        raise ValueError(f"Invalid state_types {bad}. Valid: {sorted(STATE_TYPES)}")
    return " ".join(state_types)


def _archive_request(params: Dict) -> Optional[Dict]:
    params = {"formatoptions": "enumerate", **params}
    return make_request(ARCHIVE_CGI, params=params, timeout=ARCHIVE_TIMEOUT)


def _query_failed(query: str) -> Dict:
    return {
        "error": f"archivejson.cgi query '{query}' failed. "
        "Check object names (host/service/group/contact) and the MCP server logs."
    }


def _latest_list(
    list_query: str, count_query: str, list_key: str, params: Dict, limit: int
) -> Dict:
    """Return the most recent `limit` entries of an archive list query."""
    count_data = _archive_request({**params, "query": count_query})
    if count_data is None:
        return _query_failed(count_query)
    total = count_data.get("count", 0) or 0

    entries: List[Dict] = []
    if total:
        offset = max(0, total - limit)
        data = _archive_request(
            {**params, "query": list_query, "start": offset, "count": limit}
        )
        if data is None:
            return _query_failed(list_query)
        entries = [_clean_entry(e) for e in data.get(list_key, [])]

    return {"total": total, "returned": len(entries), "items": entries}


# -----------------------------------------------------------------------------
#                                   TOOLS
# -----------------------------------------------------------------------------


def get_alert_history_fn(
    host_name: Optional[str] = None,
    service_description: Optional[str] = None,
    hostgroup: Optional[str] = None,
    servicegroup: Optional[str] = None,
    object_types: Optional[List[str]] = None,
    states: Optional[List[str]] = None,
    state_types: Optional[List[str]] = None,
    hours_back: Optional[float] = None,
    start_time=None,
    end_time=None,
    limit: int = DEFAULT_LIMIT,
) -> Dict:
    """
    Alert history (host/service state changes logged as alerts) in a time range.
    Returns the most recent `limit` alerts, oldest first, plus the total count.
    """
    if service_description and not host_name:
        raise ValueError("`service_description` requires `host_name`.")
    start, end = _time_range(hours_back, start_time, end_time, default_hours=24)
    limit = _clamp_limit(limit)

    params: Dict = {"starttime": start, "endtime": end}
    if host_name:
        params["hostname"] = host_name
    if service_description:
        params["servicedescription"] = service_description
    if hostgroup:
        params["hostgroup"] = hostgroup
    if servicegroup:
        params["servicegroup"] = servicegroup
    if object_types:
        bad = [t for t in object_types if t not in ("host", "service")]
        if bad:
            raise ValueError(f"Invalid object_types {bad}. Valid: ['host', 'service']")
        params["objecttypes"] = " ".join(object_types)
    host_states, service_states = _split_states(states)
    if host_states:
        params["hoststates"] = " ".join(host_states)
    if service_states:
        params["servicestates"] = " ".join(service_states)
    st = _validate_state_types(state_types)
    if st:
        params["statetypes"] = st

    result = _latest_list("alertlist", "alertcount", "alertlist", params, limit)
    if "error" in result:
        return result
    return {
        "range": _range_info(start, end),
        "total_alerts": result["total"],
        "returned": result["returned"],
        "alerts": result["items"],
    }


def get_state_changes_fn(
    host_name: str,
    service_description: Optional[str] = None,
    state_types: Optional[List[str]] = None,
    hours_back: Optional[float] = None,
    start_time=None,
    end_time=None,
    limit: int = DEFAULT_LIMIT,
) -> Dict:
    """
    State timeline for a single host or service. Includes the initial state at
    the start of the range and the daily "current state" entries Nagios writes
    on log rotation, which carry the plugin output (e.g. memory %) of that day.
    """
    if not host_name:
        raise ValueError("`host_name` is required.")
    start, end = _time_range(hours_back, start_time, end_time, default_hours=24 * 7)
    limit = _clamp_limit(limit)

    params: Dict = {
        "query": "statechangelist",
        "objecttype": "service" if service_description else "host",
        "hostname": host_name,
        "starttime": start,
        "endtime": end,
    }
    if service_description:
        params["servicedescription"] = service_description
    st = _validate_state_types(state_types)
    if st:
        params["statetypes"] = st

    data = _archive_request(params)
    if data is None:
        return _query_failed("statechangelist")
    entries = [_clean_entry(e) for e in data.get("statechangelist", [])]
    for e in entries:  # redundant: always the requested object
        e.pop("object_type", None)
        e.pop("host_name", None)
        e.pop("description", None)
    total = len(entries)
    entries = entries[-limit:]
    return {
        "range": _range_info(start, end),
        "host_name": host_name,
        "service_description": service_description,
        "total_changes": total,
        "returned": len(entries),
        "changes": entries,
    }


def get_notification_history_fn(
    host_name: Optional[str] = None,
    service_description: Optional[str] = None,
    hostgroup: Optional[str] = None,
    servicegroup: Optional[str] = None,
    contact_name: Optional[str] = None,
    contactgroup: Optional[str] = None,
    hours_back: Optional[float] = None,
    start_time=None,
    end_time=None,
    limit: int = DEFAULT_LIMIT,
) -> Dict:
    """
    Notifications sent (who was notified, by which method, for what) in a range.
    Returns the most recent `limit` notifications, oldest first.
    """
    if service_description and not host_name:
        raise ValueError("`service_description` requires `host_name`.")
    start, end = _time_range(hours_back, start_time, end_time, default_hours=24)
    limit = _clamp_limit(limit)

    params: Dict = {"starttime": start, "endtime": end}
    if host_name:
        params["hostname"] = host_name
    if service_description:
        params["servicedescription"] = service_description
    if hostgroup:
        params["hostgroup"] = hostgroup
    if servicegroup:
        params["servicegroup"] = servicegroup
    if contact_name:
        params["contactname"] = contact_name
    if contactgroup:
        params["contactgroup"] = contactgroup

    result = _latest_list(
        "notificationlist", "notificationcount", "notificationlist", params, limit
    )
    if "error" in result:
        return result
    return {
        "range": _range_info(start, end),
        "total_notifications": result["total"],
        "returned": result["returned"],
        "notifications": result["items"],
    }


_AVAIL_STATES = ("up", "down", "unreachable", "ok", "warning", "critical", "unknown")


def _enrich_availability(node):
    """Recursively add % per state and drop zero-valued noise fields."""
    if isinstance(node, list):
        return [_enrich_availability(n) for n in node]
    if not isinstance(node, dict):
        return node

    out = {}
    for k, v in node.items():
        if isinstance(v, (dict, list)):
            out[k] = _enrich_availability(v)
        elif (k.startswith("scheduled_time_") or k.startswith("time_indeterminate")) and not v:
            continue
        else:
            out[k] = v

    state_secs = {s: node.get(f"time_{s}") for s in _AVAIL_STATES if f"time_{s}" in node}
    if state_secs:
        indeterminate = (node.get("time_indeterminate_nodata") or 0) + (
            node.get("time_indeterminate_notrunning") or 0
        )
        total = sum(v or 0 for v in state_secs.values()) + indeterminate
        if total > 0:
            out["percent"] = {
                s: round((v or 0) * 100 / total, 3) for s, v in state_secs.items()
            }
            if indeterminate:
                out["percent"]["indeterminate"] = round(indeterminate * 100 / total, 3)
    return out


def get_availability_fn(
    object_type: str = "services",
    host_name: Optional[str] = None,
    service_description: Optional[str] = None,
    hostgroup: Optional[str] = None,
    servicegroup: Optional[str] = None,
    state_types: Optional[List[str]] = None,
    hours_back: Optional[float] = None,
    start_time=None,
    end_time=None,
) -> Dict:
    """
    Availability report: seconds and % of time spent in each state.
    object_type: hosts | hostgroups | services | servicegroups.
    """
    object_type = (object_type or "services").lower()
    if object_type not in AVAILABILITY_OBJECT_TYPES:
        raise ValueError(
            f"Invalid object_type '{object_type}'. Valid: {sorted(AVAILABILITY_OBJECT_TYPES)}"
        )
    if object_type == "hostgroups" and not hostgroup:
        raise ValueError("`hostgroup` is required when object_type is 'hostgroups'.")
    if object_type == "servicegroups" and not servicegroup:
        raise ValueError(
            "`servicegroup` is required when object_type is 'servicegroups'."
        )
    if object_type == "hosts" and not (host_name or hostgroup):
        raise ValueError(
            "Provide `host_name` or `hostgroup` (an all-hosts report is too large)."
        )
    if object_type == "services" and not (host_name or service_description or servicegroup):
        raise ValueError(
            "Provide `host_name`, `service_description` or `servicegroup` "
            "(an all-services report is too large)."
        )
    start, end = _time_range(hours_back, start_time, end_time, default_hours=24 * 7)

    params: Dict = {
        "query": "availability",
        "availabilityobjecttype": object_type,
        "starttime": start,
        "endtime": end,
    }
    if host_name:
        params["hostname"] = host_name
    if service_description:
        params["servicedescription"] = service_description
    if hostgroup:
        params["hostgroup"] = hostgroup
    if servicegroup:
        params["servicegroup"] = servicegroup
    st = _validate_state_types(state_types)
    if st:
        params["statetypes"] = st

    data = _archive_request(params)
    if data is None:
        return _query_failed("availability")
    data = {k: v for k, v in data.items() if k != "selectors"}
    return {"range": _range_info(start, end), **_enrich_availability(data)}

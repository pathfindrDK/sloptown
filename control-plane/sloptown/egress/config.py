"""Egress throttling settings from edge/egress.env (or the process environment)."""

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_ENV_FILE = Path(__file__).resolve().parents[3] / "edge" / "egress.env"

KEYS = (
    "EGRESS_ALLOWLIST",
    "EGRESS_RPS_PER_PROJECT",
    "EGRESS_BURST_PER_PROJECT",
    "EGRESS_MAX_CONCURRENT_PER_PROJECT",
    "INFERENCE_RPM_PER_PROJECT",
    "INFERENCE_RPM_GLOBAL",
    "EGRESS_MAX_BODY_BYTES",
    "EGRESS_TIMEOUT_SECONDS",
    "EGRESS_PROXY_PORT",
    "EGRESS_HOST_RPM_PER_PROJECT",
    "EGRESS_HOST_RPM_GLOBAL",
    "SEARCH_RPM_PER_PROJECT",
    "SEARCH_RPM_GLOBAL",
    "SEARCH_RPM_PER_APP",
    "SEARCH_TOKENS_PER_CALL",
    "FETCH_RPM_PER_PROJECT",
    "FETCH_RPM_GLOBAL",
    "FETCH_MAX_BYTES",
    "FETCH_TIMEOUT_SECONDS",
    "FETCH_MAX_CHARS",
    "FETCH_BLOCKED_NETS",
)


def env_file_path() -> Path:
    return Path(os.environ.get("SLOPTOWN_EGRESS_ENV_FILE", DEFAULT_ENV_FILE))


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text()
    except FileNotFoundError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


@dataclass
class EgressConfig:
    allowlist: list[str] = field(default_factory=list)
    rps_per_project: float = 10
    burst_per_project: int = 30
    max_concurrent_per_project: int = 8
    inference_rpm_per_project: int = 60
    inference_rpm_global: int = 600
    max_body_bytes: int = 8 * 1024 * 1024
    timeout_seconds: float = 120
    proxy_port: int = 8201
    # Per external host, so a Vibe (or all of them together) can't flood one service.
    host_rpm_per_project: int = 60
    host_rpm_global: int = 300
    # Web searches (/search/web, Brave) per minute: per Vibe, and across all Vibes
    # (keep the global one within the Brave plan's rate).
    search_rpm_per_project: int = 20
    search_rpm_global: int = 60
    # Searches per minute by one published app (all its users together), and what one
    # app search costs on the app's weekly AI budget, in tokens.
    search_rpm_per_app: int = 30
    search_tokens_per_call: int = 2000
    # Web pages the build agent opens (/fetch/web): per Vibe and across all per minute,
    # the most bytes read from one page, the total time for one fetch (redirects
    # included), the most characters of text handed back per call (the tool pages
    # through longer ones with `start`), and extra CIDRs never fetched (the host's own
    # public addresses; private, loopback, link-local and metadata ranges always are).
    fetch_rpm_per_project: int = 30
    fetch_rpm_global: int = 300
    fetch_max_bytes: int = 5 * 1024 * 1024
    fetch_timeout_seconds: float = 20
    fetch_max_chars: int = 40000
    fetch_blocked_nets: list[str] = field(default_factory=list)

    @classmethod
    def load(cls) -> "EgressConfig":
        """File values first, process environment overrides (quadlet EnvironmentFile sets both)."""
        raw = {**parse_env_file(env_file_path()), **{k: os.environ[k] for k in KEYS if k in os.environ}}
        cfg = cls()
        if raw.get("EGRESS_ALLOWLIST"):
            cfg.allowlist = [h.strip().lower() for h in raw["EGRESS_ALLOWLIST"].split(",") if h.strip()]
        if raw.get("FETCH_BLOCKED_NETS"):
            cfg.fetch_blocked_nets = [n.strip() for n in raw["FETCH_BLOCKED_NETS"].split(",") if n.strip()]
        conv = {
            "EGRESS_RPS_PER_PROJECT": ("rps_per_project", float),
            "EGRESS_BURST_PER_PROJECT": ("burst_per_project", int),
            "EGRESS_MAX_CONCURRENT_PER_PROJECT": ("max_concurrent_per_project", int),
            "INFERENCE_RPM_PER_PROJECT": ("inference_rpm_per_project", int),
            "INFERENCE_RPM_GLOBAL": ("inference_rpm_global", int),
            "EGRESS_MAX_BODY_BYTES": ("max_body_bytes", int),
            "EGRESS_TIMEOUT_SECONDS": ("timeout_seconds", float),
            "EGRESS_PROXY_PORT": ("proxy_port", int),
            "EGRESS_HOST_RPM_PER_PROJECT": ("host_rpm_per_project", int),
            "EGRESS_HOST_RPM_GLOBAL": ("host_rpm_global", int),
            "SEARCH_RPM_PER_PROJECT": ("search_rpm_per_project", int),
            "SEARCH_RPM_GLOBAL": ("search_rpm_global", int),
            "SEARCH_RPM_PER_APP": ("search_rpm_per_app", int),
            "SEARCH_TOKENS_PER_CALL": ("search_tokens_per_call", int),
            "FETCH_RPM_PER_PROJECT": ("fetch_rpm_per_project", int),
            "FETCH_RPM_GLOBAL": ("fetch_rpm_global", int),
            "FETCH_MAX_BYTES": ("fetch_max_bytes", int),
            "FETCH_TIMEOUT_SECONDS": ("fetch_timeout_seconds", float),
            "FETCH_MAX_CHARS": ("fetch_max_chars", int),
        }
        for key, (attr, typ) in conv.items():
            if raw.get(key):
                setattr(cfg, attr, typ(raw[key]))
        return cfg

    def public(self) -> dict:
        """Shape returned by GET /admin/v1/egress-settings."""
        d = asdict(self)
        return {
            "allowlist": d["allowlist"],
            "rpsPerProject": d["rps_per_project"],
            "burstPerProject": d["burst_per_project"],
            "maxConcurrentPerProject": d["max_concurrent_per_project"],
            "inferenceRpmPerProject": d["inference_rpm_per_project"],
            "inferenceRpmGlobal": d["inference_rpm_global"],
            "maxBodyBytes": d["max_body_bytes"],
            "timeoutSeconds": d["timeout_seconds"],
            "proxyPort": d["proxy_port"],
            "hostRpmPerProject": d["host_rpm_per_project"],
            "hostRpmGlobal": d["host_rpm_global"],
            "searchRpmPerProject": d["search_rpm_per_project"],
            "searchRpmGlobal": d["search_rpm_global"],
            "searchRpmPerApp": d["search_rpm_per_app"],
            "searchTokensPerCall": d["search_tokens_per_call"],
            "fetchRpmPerProject": d["fetch_rpm_per_project"],
            "fetchRpmGlobal": d["fetch_rpm_global"],
            "fetchMaxBytes": d["fetch_max_bytes"],
            "fetchTimeoutSeconds": d["fetch_timeout_seconds"],
            "fetchMaxChars": d["fetch_max_chars"],
            "fetchBlockedNets": d["fetch_blocked_nets"],
            "source": "env",
            "editable": False,
        }


def host_allowed(allowlist: list[str], host: str, port: int) -> bool:
    host = host.lower().rstrip(".")
    for entry in allowlist:
        pattern, _, pport = entry.partition(":")
        if pport and int(pport) != port:
            continue
        if pattern.startswith("*."):
            if host.endswith(pattern[1:]):
                return True
        elif host == pattern:
            return True
    return False

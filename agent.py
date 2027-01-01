#!/usr/bin/env python3
"""Lunas autonomous escrow agent for the Soroban contract on Stellar testnet.

Supported .env / environment variables:
  AGENT_SECRET            S... secret key of the agent account (required)
  CONTRACT_ID             default CDHAP5JQNE6BFDW6YNP3BOBWKJYEGIYA5M4LGTTKI3A6EUMEQFCKH7NF
  SOROBAN_RPC_URL         default https://soroban-testnet.stellar.org
  HORIZON_URL             fallback account loader
  NETWORK_PASSPHRASE      default Stellar testnet passphrase
  INVOICE_IDS             comma separated invoice ids
  INVOICES_FILE           optional file with invoice ids (default invoices.json)
  HASHES_FILE             optional JSON {invoice_id: expected_sha256}
  DELIVERABLES_FILE       optional JSON {invoice_id: deliverable_url}
  PROOF_LOG               default lunas_proof.jsonl
  STATE_FILE              default lunas_agent_state.json
  POLL_INTERVAL           default 15 seconds
  INVOICE_ID_TYPE         auto|u64|u32|i64|i32|string|symbol
  HASH_ARG_TYPE           auto|bytes|hex
  AUTO_REFUND             default 1
  DISCOVER_EVENTS         default auto
  DRY_RUN                 default 0
  FETCH_TIMEOUT           default 30 seconds
  FETCH_RETRIES           default 3
  MAX_DELIVERABLE_BYTES   default 268435456
  TX_TIMEOUT              default 60 seconds
  POLL_ATTEMPTS           default 30
  BASE_FEE_STROOPS        optional fixed base fee
  IPFS_GATEWAY            default https://ipfs.io/ipfs/
  ARWEAVE_GATEWAY         default https://arweave.net/
  FETCH_HEADERS_JSON      optional extra HTTP headers JSON
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from stellar_sdk import (
    Address,
    Keypair,
    Network,
    SorobanServer,
    TransactionBuilder,
    scval,
)

try:
    from stellar_sdk.soroban_rpc import EventFilter, EventFilterType
except Exception:
    EventFilter = None
    EventFilterType = None

DEFAULT_CONTRACT_ID = "CDHAP5JQNE6BFDW6YNP3BOBWKJYEGIYA5M4LGTTKI3A6EUMEQFCKH7NF"

STATUS_FIELDS = ["status", "state", "phase", "stage"]
URL_FIELDS = [
    "deliverableurl",
    "deliverableuri",
    "deliverablelink",
    "deliverable",
    "url",
    "uri",
    "link",
    "proofurl",
]
HASH_FIELDS = [
    "deliverablehash",
    "expectedhash",
    "expectedsha256",
    "sha256",
    "hash",
    "proofhash",
    "contenthash",
    "deliverablechecksum",
    "checksum",
]
DEADLINE_FIELDS = [
    "deadline",
    "deadlinets",
    "deadlinetimestamp",
    "expiresat",
    "expiry",
    "expires",
    "expiresatledger",
    "deadlineledger",
    "deadlineseq",
    "expiryledger",
]
AMOUNT_FIELDS = ["amount", "amt", "value", "price"]
FUNDED_FIELDS = ["funded", "isfunded", "escrowfunded"]
NESTED_FIELDS = [
    "deliverable",
    "deliverableinfo",
    "deliverablemeta",
    "proof",
    "artifact",
    "metadata",
    "details",
]

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_FEE_CACHE: dict[str, tuple[float, int]] = {}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_dotenv(path: str = ".env") -> None:
    p = Path(path)
    if not p.is_file():
        return
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "y", "on")


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError:
        return default


def _split_ids(text: str) -> list[str]:
    if not text:
        return []
    return [part.strip() for part in re.split(r"[\s,;]+", text) if part.strip()]


def network_passphrase_from_env() -> str:
    explicit = os.getenv("NETWORK_PASSPHRASE")
    if explicit:
        return explicit
    name = (os.getenv("STELLAR_NETWORK") or "testnet").strip().lower()
    if name in ("public", "mainnet", "pubnet"):
        return Network.PUBLIC_NETWORK_PASSPHRASE
    if name == "futurenet":
        return getattr(Network, "FUTURENET_NETWORK_PASSPHRASE", Network.TESTNET_NETWORK_PASSPHRASE)
    return Network.TESTNET_NETWORK_PASSPHRASE


@dataclass
class Config:
    contract_id: str
    rpc_url: str
    horizon_url: str
    network_passphrase: str
    agent_keypair: Keypair
    agent_public: str
    server: SorobanServer
    proof_log: Path
    state_file: Path
    invoices_file: Path
    hashes_file: Optional[Path]
    deliverables_file: Optional[Path]
    invoice_ids: list[str]
    id_type: str
    hash_arg_type: str
    poll_interval: float
    fetch_timeout: float
    fetch_retries: int
    max_deliverable_bytes: int
    auto_refund: bool
    discover_events: bool
    dry_run: bool
    tx_timeout: int
    poll_attempts: int
    base_fee: Optional[int]
    ipfs_gateway: str
    arweave_gateway: str
    fetch_headers: dict[str, str]


def build_config(args: argparse.Namespace) -> Config:
    load_dotenv()

    secret = (
        args.secret
        or os.getenv("AGENT_SECRET")
        or os.getenv("AGENT_SECRET_KEY")
        or os.getenv("STELLAR_SECRET_KEY")
        or ""
    ).strip()
    if not secret:
        raise SystemExit("AGENT_SECRET (S...) is required")
    try:
        keypair = Keypair.from_secret(secret)
    except Exception as exc:
        raise SystemExit(f"invalid AGENT_SECRET: {exc}")

    contract_id = (
        os.getenv("CONTRACT_ID")
        or os.getenv("LUNAS_CONTRACT_ID")
        or DEFAULT_CONTRACT_ID
    ).strip()
    rpc_url = (
        args.rpc_url
        or os.getenv("SOROBAN_RPC_URL")
        or "https://soroban-testnet.stellar.org"
    ).strip()
    horizon_url = (os.getenv("HORIZON_URL") or "https://horizon-testnet.stellar.org").strip()
    network_passphrase = network_passphrase_from_env()
    server = SorobanServer(rpc_url)

    ids: list[str] = []
    seen: set[str] = set()
    for item in _split_ids(os.getenv("INVOICE_IDS", "")) + list(args.invoice_ids or []):
        if item not in seen:
            seen.add(item)
            ids.append(item)

    if os.getenv("DISCOVER_EVENTS") is not None:
        discover_events = env_bool("DISCOVER_EVENTS", False)
    else:
        discover_events = len(ids) == 0

    id_type = (args.id_type or os.getenv("INVOICE_ID_TYPE") or "auto").strip().lower()
    if id_type not in ("auto", "u64", "u32", "i64", "i32", "string", "symbol"):
        raise SystemExit(f"invalid INVOICE_ID_TYPE: {id_type}")
    hash_arg_type = (args.hash_arg_type or os.getenv("HASH_ARG_TYPE") or "auto").strip().lower()
    if hash_arg_type == "string":
        hash_arg_type = "hex"
    if hash_arg_type not in ("auto", "bytes", "hex"):
        raise SystemExit(f"invalid HASH_ARG_TYPE: {hash_arg_type}")

    proof_log = Path(
        args.proof_log or os.getenv("PROOF_LOG") or "lunas_proof.jsonl"
    ).expanduser()
    state_file = Path(
        args.state_file or os.getenv("STATE_FILE") or "lunas_agent_state.json"
    ).expanduser()
    invoices_file = Path(os.getenv("INVOICES_FILE") or "invoices.json").expanduser()
    hashes_env = os.getenv("HASHES_FILE")
    deliverables_env = os.getenv("DELIVERABLES_FILE")
    hashes_file = Path(hashes_env).expanduser() if hashes_env else None
    deliverables_file = Path(deliverables_env).expanduser() if deliverables_env else None

    base_fee: Optional[int] = None
    raw_fee = os.getenv("BASE_FEE_STROOPS")
    if raw_fee:
        try:
            base_fee = int(raw_fee.strip())
        except ValueError:
            base_fee = None

    fetch_headers: dict[str, str] = {}
    raw_headers = os.getenv("FETCH_HEADERS_JSON")
    if raw_headers:
        try:
            parsed = json.loads(raw_headers)
            if isinstance(parsed, dict):
                fetch_headers = {str(k): str(v) for k, v in parsed.items()}
        except Exception:
            pass

    poll_interval = (
        args.poll_interval
        if args.poll_interval is not None
        else env_float("POLL_INTERVAL", 15.0)
    )

    return Config(
        contract_id=contract_id,
        rpc_url=rpc_url,
        horizon_url=horizon_url,
        network_passphrase=network_passphrase,
        agent_keypair=keypair,
        agent_public=keypair.public_key,
        server=server,
        proof_log=proof_log,
        state_file=state_file,
        invoices_file=invoices_file,
        hashes_file=hashes_file,
        deliverables_file=deliverables_file,
        invoice_ids=ids,
        id_type=id_type,
        hash_arg_type=hash_arg_type,
        poll_interval=max(1.0, poll_interval),
        fetch_timeout=max(1.0, env_float("FETCH_TIMEOUT", 30.0)),
        fetch_retries=max(1, env_int("FETCH_RETRIES", 3)),
        max_deliverable_bytes=max(1024, env_int("MAX_DELIVERABLE_BYTES", 256 * 1024 * 1024)),
        auto_refund=env_bool("AUTO_REFUND", True),
        discover_events=discover_events,
        dry_run=env_bool("DRY_RUN", False),
        tx_timeout=max(5, env_int("TX_TIMEOUT", 60)),
        poll_attempts=max(1, env_int("POLL_ATTEMPTS", 30)),
        base_fee=base_fee,
        ipfs_gateway=(os.getenv("IPFS_GATEWAY") or "https://ipfs.io/ipfs/").rstrip("/") + "/",
        arweave_gateway=(os.getenv("ARWEAVE_GATEWAY") or "https://arweave.net/").rstrip("/") + "/",
        fetch_headers=fetch_headers,
    )


def load_mapping(path: Optional[Path]) -> dict[str, Any]:
    if not path:
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[warn] cannot read {path}: {exc}", flush=True)
        return {}
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items()}
    except Exception as exc:
        print(f"[warn] invalid JSON in {path}: {exc}", flush=True)
    return {}


def load_invoice_ids_file(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return []
    except Exception as exc:
        print(f"[warn] cannot read {path}: {exc}", flush=True)
        return []
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return _split_ids(text)
    items: Any = data
    if isinstance(data, dict):
        items = data.get("invoice_ids")
        if items is None:
            items = data.get("invoices")
        if items is None:
            items = list(data.keys())
    out: list[str] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                value = item.get("invoice_id", item.get("id"))
                if value is not None:
                    out.append(str(value))
            elif item is not None:
                out.append(str(item))
    return out


def norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def field_from(mapping: Any, aliases: list[str]) -> Any:
    if not isinstance(mapping, dict):
        return None
    normed: dict[str, Any] = {}
    for key, value in mapping.items():
        normed.setdefault(norm_key(key), value)
    for alias in aliases:
        key = norm_key(alias)
        if key in normed:
            value = normed[key]
            if value is not None and value != "":
                return value
    return None


def as_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, Address):
        return str(value)
    if isinstance(value, (str, int, float)):
        return str(value)
    return str(value)


def parse_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"-?\d+", text):
            try:
                return int(text)
            except ValueError:
                return None
    return None


def normalize_hash(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if len(raw) == 32:
            return raw.hex()
        try:
            text = raw.decode("ascii").strip()
        except UnicodeDecodeError:
            return raw.hex()
        return normalize_hash(text)
    if isinstance(value, (list, tuple)):
        try:
            raw = bytes(int(item) for item in value)
            if len(raw) == 32:
                return raw.hex()
            return normalize_hash(raw.decode("ascii", "ignore"))
        except Exception:
            return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text.startswith("sha256:"):
            text = text[7:].strip()
        if text.startswith("0x"):
            text = text[2:].strip()
        if _HEX64_RE.match(text):
            return text
        try:
            raw = base64.b64decode(text, validate=True)
            if len(raw) == 32:
                return raw.hex()
        except Exception:
            pass
    return None


def status_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "ignore").strip().lower()
    if isinstance(value, (list, tuple)):
        return " ".join(part for part in (status_text(v) for v in value) if part).strip()
    if isinstance(value, dict):
        for key in ("tag", "name", "status", "variant", "state", "type"):
            found = field_from(value, [key])
            if found is not None:
                return status_text(found)
        return " ".join(part for part in (status_text(v) for v in value.values()) if part).strip()
    return str(value).strip().lower()


def is_terminal_status(status: str) -> bool:
    if "unpaid" in status:
        return False
    return any(
        token in status
        for token in ("releas", "refund", "complet", "settl", "paid", "cancel", "close", "done")
    )


def is_attested_status(status: str) -> bool:
    return any(token in status for token in ("attest", "deliver", "approv"))


def resolve_deliverable_url(url: str, cfg: Config) -> str:
    text = url.strip()
    if text.lower().startswith("ipfs://"):
        return cfg.ipfs_gateway + text[len("ipfs://"):].lstrip("/")
    if text.lower().startswith("ar://"):
        return cfg.arweave_gateway + text[len("ar://"):].lstrip("/")
    return text


def sha256_of_url(url: str, cfg: Config) -> tuple[str, int]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("", "file"):
        if parsed.scheme == "file":
            path = Path(urllib.request.url2pathname(parsed.path))
        else:
            path = Path(url)
        if not path.is_file():
            raise FileNotFoundError(str(path))
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > cfg.max_deliverable_bytes:
                    raise ValueError(
                        f"deliverable exceeds MAX_DELIVERABLE_BYTES ({cfg.max_deliverable_bytes})"
                    )
                digest.update(chunk)
        return digest.hexdigest(), size

    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"unsupported deliverable URL scheme: {parsed.scheme or 'none'}")

    headers = {"User-Agent": "lunas-agent/1.0"}
    headers.update(cfg.fetch_headers)
    last_error: Optional[Exception] = None

    for attempt in range(1, cfg.fetch_retries + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            digest = hashlib.sha256()
            size = 0
            with urllib.request.urlopen(request, timeout=cfg.fetch_timeout) as response:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > cfg.max_deliverable_bytes:
                        raise ValueError(
                            f"deliverable exceeds MAX_DELIVERABLE_BYTES ({cfg.max_deliverable_bytes})"
                        )
                    digest.update(chunk)
            return digest.hexdigest(), size
        except Exception as exc:
            last_error = exc
            if attempt < cfg.fetch_retries:
                time.sleep(min(2 ** attempt, 10))
    if last_error is not None:
        raise last_error
    raise RuntimeError("deliverable fetch failed")


def scalar_scval(kind: str, value: str) -> Any:
    if kind == "u64":
        return scval.to_uint64(int(value))
    if kind == "u32":
        number = int(value)
        if number < 0 or number > 2**32 - 1:
            raise ValueError("u32 out of range")
        return scval.to_uint32(number)
    if kind == "i64":
        return scval.to_int64(int(value))
    if kind == "i32":
        number = int(value)
        if number < -(2**31) or number > 2**31 - 1:
            raise ValueError("i32 out of range")
        return scval.to_int32(number)
    if kind == "string":
        return scval.to_string(str(value))
    if kind == "symbol":
        return scval.to_symbol(str(value))
    raise ValueError(f"unsupported scalar kind: {kind}")


def id_scval_candidates(invoice_id: str, preferred: str = "auto") -> list[tuple[str, Any]]:
    value = str(invoice_id).strip()
    requested = (preferred or "auto").strip().lower()
    kinds: list[str] = []
    if requested != "auto":
        kinds.append(requested)
    if value.isdigit():
        for kind in ("u64", "u32", "i64", "i32", "string", "symbol"):
            if kind not in kinds:
                kinds.append(kind)
    else:
        for kind in ("string", "symbol"):
            if kind not in kinds:
                kinds.append(kind)
    if requested != "auto":
        for kind in ("string", "symbol"):
            if kind not in kinds:
                kinds.append(kind)
    out: list[tuple[str, Any]] = []
    for kind in kinds:
        try:
            out.append((kind, scalar_scval(kind, value)))
        except Exception:
            continue
    if not out:
        raise ValueError(f"cannot encode invoice id: {value!r}")
    return out


def hash_scval_candidates(digest: bytes, preferred: str = "auto") -> list[tuple[str, Any]]:
    requested = (preferred or "auto").strip().lower()
    if requested == "string":
        requested = "hex"
    order: list[str] = []
    if requested != "auto":
        order.append(requested)
    for kind in ("bytes", "hex"):
        if kind not in order:
            order.append(kind)
    out: list[tuple[str, Any]] = []
    for kind in order:
        if kind == "bytes":
            out.append(("bytes", scval.to_bytes(digest)))
        elif kind == "hex":
            out.append(("hex", scval.to_string(digest.hex())))
    return out


def id_param_candidates(cfg: Config, invoice_id: str) -> list[tuple[str, list[Any]]]:
    return [(kind, [sv]) for kind, sv in id_scval_candidates(invoice_id, cfg.id_type)]


def attest_param_candidates(
    cfg: Config, invoice_id: str, digest: bytes
) -> list[tuple[str, list[Any]]]:
    id_candidates = id_scval_candidates(invoice_id, cfg.id_type)
    hash_candidates = hash_scval_candidates(digest, cfg.hash_arg_type)
    out: list[tuple[str, list[Any]]] = []
    for id_kind, id_sv in id_candidates:
        for hash_kind, hash_sv in hash_candidates:
            out.append((f"{id_kind}/{hash_kind}", [id_sv, hash_sv]))
    return out


def parse_typed_arg(spec: str) -> Any:
    tag, sep, value = spec.partition(":")
    if not sep:
        raise ValueError(f"argument must be typed as type:value, got {spec!r}")
    kind = tag.strip().lower()
    if kind == "u32":
        return scval.to_uint32(int(value))
    if kind == "u64":
        return scval.to_uint64(int(value))
    if kind == "i32":
        return scval.to_int32(int(value))
    if kind == "i64":
        return scval.to_int64(int(value))
    if kind == "u128":
        return scval.to_uint128(int(value))
    if kind == "i128":
        return scval.to_int128(int(value))
    if kind == "bool":
        return scval.to_bool(value.strip().lower() in ("1", "true", "yes", "y", "on"))
    if kind == "void":
        return scval.to_void()
    if kind == "address":
        return scval.to_address(value)
    if kind in ("string", "str"):
        return scval.to_string(value)
    if kind == "symbol":
        return scval.to_symbol(value)
    if kind == "bytes":
        return scval.to_bytes(value.encode("utf-8"))
    if kind in ("bytes_hex", "bytes32", "hex"):
        raw = value[2:] if value.lower().startswith("0x") else value
        return scval.to_bytes(bytes.fromhex(raw))
    raise ValueError(f"unsupported typed argument: {kind}")


def decode_scval_xdr(xdr_b64: str) -> Any:
    to_native = getattr(scval, "to_native", None)
    if to_native is not None:
        return to_native(xdr_b64)
    from stellar_sdk import xdr as stellar_xdr

    if hasattr(stellar_xdr.SCVal, "from_xdr_base64"):
        sv = stellar_xdr.SCVal.from_xdr_base64(xdr_b64)
    else:
        sv = stellar_xdr.SCVal.from_xdr(xdr_b64)
    from_scval = getattr(scval, "from_scval", None)
    if from_scval is not None:
        return from_scval(sv)
    return sv


def collect_invoice_ids(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if norm_key(key) in ("invoiceid", "invoice") and isinstance(value, (int, str)) and not isinstance(value, bool):
                out.add(str(value))
        for value in obj.values():
            collect_invoice_ids(value, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            collect_invoice_ids(item, out)


def parse_invoice(
    raw: dict[str, Any],
    invoice_id: str,
    hash_overrides: dict[str, str],
    url_overrides: dict[str, str],
) -> dict[str, Any]:
    inv = raw if isinstance(raw, dict) else {}
    nested = field_from(inv, NESTED_FIELDS)

    status_raw = field_from(inv, STATUS_FIELDS)
    url_raw = field_from(inv, URL_FIELDS)
    hash_raw = field_from(inv, HASH_FIELDS)

    if isinstance(nested, dict):
        if url_raw is None:
            url_raw = field_from(nested, URL_FIELDS)
        if hash_raw is None:
            hash_raw = field_from(nested, HASH_FIELDS)

    url = as_text(url_raw)
    if url is None:
        url = url_overrides.get(str(invoice_id))

    expected_hash = normalize_hash(hash_raw)
    if expected_hash is None:
        expected_hash = hash_overrides.get(str(invoice_id))

    status = status_text(status_raw)
    deadline = parse_int(field_from(inv, DEADLINE_FIELDS))
    amount = parse_int(field_from(inv, AMOUNT_FIELDS))

    funded_flag = field_from(inv, FUNDED_FIELDS)
    if isinstance(funded_flag, bool):
        funded = funded_flag
    elif funded_flag is not None:
        funded = str(funded_flag).strip().lower() not in ("false", "0", "no", "none", "")
    else:
        funded = not any(
            token in status for token in ("creat", "draft", "unfund", "await", "pending")
        )

    return {
        "invoice_id": str(invoice_id),
        "status": status,
        "status_raw": status_raw,
        "url": url,
        "expected_hash": expected_hash,
        "deadline": deadline,
        "amount": amount,
        "funded": funded,
        "terminal": is_terminal_status(status),
        "attested": is_attested_status(status),
        "raw": raw,
    }


def load_account(cfg: Config) -> Any:
    try:
        return cfg.server.load_account(cfg.agent_public)
    except AttributeError:
        from stellar_sdk import Server

        return Server(cfg.horizon_url).load_account(cfg.agent_public)


def get_base_fee(cfg: Config) -> int:
    if cfg.base_fee is not None:
        return cfg.base_fee
    now = time.time()
    cached = _FEE_CACHE.get(cfg.rpc_url)
    if cached and now - cached[0] < 60:
        return cached[1]
    fee = 100
    try:
        stats = cfg.server.get_fee_stats()
        dist = getattr(stats, "soroban_inclusion_fee", None)
        value = getattr(dist, "min", None)
        if value is None:
            fallback = getattr(stats, "inclusion_fee", None)
            value = getattr(fallback, "min", None)
        fee = max(100, int(value or 100))
    except Exception:
        fee = 100
    _FEE_CACHE[cfg.rpc_url] = (now, fee)
    return fee


def build_transaction(cfg: Config, function_name: str, params: list[Any]) -> Any:
    account = load_account(cfg)
    builder = TransactionBuilder(
        source_account=account,
        network_passphrase=cfg.network_passphrase,
        base_fee=get_base_fee(cfg),
    )
    builder.append_invoke_contract_function_op(
        contract_id=cfg.contract_id,
        function_name=function_name,
        parameters=params,
    )
    builder.set_timeout(cfg.tx_timeout)
    return builder.build()


def prepare_transaction(server: Any, tx: Any, sim: Any) -> Any:
    if hasattr(server, "prepare_transaction"):
        try:
            return server.prepare_transaction(tx, sim)
        except TypeError:
            return server.prepare_transaction(tx)
    return server.assemble_transaction(tx, sim)


def enum_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def read_contract_value(
    cfg: Config,
    function_name: str,
    param_candidates: list[tuple[str, list[Any]]],
) -> tuple[Any, str]:
    last_error = "no parameter candidates"
    for label, params in param_candidates:
        try:
            tx = build_transaction(cfg, function_name, params)
            sim = cfg.server.simulate_transaction(tx)
        except Exception as exc:
            last_error = f"{label}: {exc}"
            continue
        if getattr(sim, "error", None):
            last_error = f"{label}: simulate error: {sim.error}"
            continue
        results = getattr(sim, "results", None) or []
        if not results:
            last_error = f"{label}: simulation returned no results"
            continue
        try:
            value = decode_scval_xdr(results[0].xdr)
        except Exception as exc:
            last_error = f"{label}: decode error: {exc}"
            continue
        return value, label
    raise RuntimeError(f"{function_name} simulation failed: {last_error}")


def get_invoice_raw(cfg: Config, invoice_id: str) -> tuple[Any, str]:
    return read_contract_value(
        cfg, "get_invoice", id_param_candidates(cfg, invoice_id)
    )


def wait_for_tx(cfg: Config, tx_hash: str) -> Any:
    last_response = None
    for attempt in range(cfg.poll_attempts):
        try:
            response = cfg.server.get_transaction(tx_hash)
        except Exception:
            response = None
        if response is not None:
            last_response = response
            status = enum_value(getattr(response, "status", ""))
            if status == "SUCCESS":
                return response
            if status == "FAILED":
                raise RuntimeError(
                    f"tx {tx_hash} failed result_xdr={getattr(response, 'result_xdr', None)}"
                )
        time.sleep(1.0 if attempt < 5 else 2.0)
    status = enum_value(getattr(last_response, "status", "NOT_FOUND")) if last_response is not None else "NOT_FOUND"
    raise RuntimeError(f"tx {tx_hash} not confirmed status={status}")


@dataclass
class TxOutcome:
    tx_hash: str
    ledger: Optional[int]
    status: str
    result_xdr: Optional[str] = None
    dry_run: bool = False


def invoke_contract(
    cfg: Config,
    function_name: str,
    param_candidates: list[tuple[str, list[Any]]],
    *,
    submit: bool = True,
) -> TxOutcome:
    simulated = None
    last_error = "no parameter candidates"

    for label, params in param_candidates:
        try:
            tx = build_transaction(cfg, function_name, params)
            sim = cfg.server.simulate_transaction(tx)
        except Exception as exc:
            last_error = f"{label}: {exc}"
            continue
        if getattr(sim, "error", None):
            last_error = f"{label}: simulate error: {sim.error}"
            continue
        results = getattr(sim, "results", None) or []
        if not results:
            last_error = f"{label}: simulation returned no results"
            continue
        simulated = (label, tx, sim)
        break

    if simulated is None:
        raise RuntimeError(f"{function_name} simulation failed: {last_error}")

    label, tx, sim = simulated

    if cfg.dry_run or not submit:
        return TxOutcome("DRY_RUN", None, "DRY_RUN", None, dry_run=True)

    try:
        prepared = prepare_transaction(cfg.server, tx, sim)
        prepared.sign(cfg.agent_keypair)
        send = None
        status_value = ""
        for attempt in range(4):
            send = cfg.server.send_transaction(prepared)
            status_value = enum_value(send.status)
            if status_value == "TRY_AGAIN_LATER":
                time.sleep(2.0 * (attempt + 1))
                continue
            break

        if status_value == "ERROR":
            raise RuntimeError(
                f"send ERROR error_result_xdr={getattr(send, 'error_result_xdr', None)}"
            )
        if status_value == "TRY_AGAIN_LATER":
            raise RuntimeError("send TRY_AGAIN_LATER")
        if send is None or not getattr(send, "hash", None):
            raise RuntimeError("sendTransaction returned no hash")

        tx_hash = send.hash
        polled = wait_for_tx(cfg, tx_hash)
        return TxOutcome(
            tx_hash=tx_hash,
            ledger=getattr(polled, "ledger", None),
            status=enum_value(getattr(polled, "status", "SUCCESS")),
            result_xdr=getattr(polled, "result_xdr", None),
        )
    except Exception as exc:
        raise RuntimeError(f"{function_name} ({label}) submit failed: {exc}") from exc


def is_expired(cfg: Config, deadline: Optional[int]) -> bool:
    if deadline is None:
        return False
    now = int(time.time())
    if deadline > 10**12:
        return now * 1000 >= deadline
    if deadline > 10**9:
        return now >= deadline
    try:
        latest = int(cfg.server.get_latest_ledger().sequence)
        return latest >= deadline
    except Exception:
        return False


class Agent:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = self._load_state()
        self.hash_overrides: dict[str, str] = {}
        self.url_overrides: dict[str, str] = {}
        self.last_notes: dict[str, str] = {}
        self.cooldowns: dict[str, float] = {}
        self._load_overrides()

    def _load_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cfg.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("invoice_ids", [])
                data.setdefault("event_cursor", None)
                data.setdefault("terminal_invoice_ids", {})
                return data
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"[warn] state load failed: {exc}", flush=True)
        return {"invoice_ids": [], "event_cursor": None, "terminal_invoice_ids": {}}

    def _save_state(self) -> None:
        try:
            self.cfg.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cfg.state_file.with_name(self.cfg.state_file.name + ".tmp")
            tmp.write_text(
                json.dumps(self.state, indent=2, sort_keys=True, default=str),
                encoding="utf-8",
            )
            os.replace(tmp, self.cfg.state_file)
        except Exception as exc:
            print(f"[warn] state save failed: {exc}", flush=True)

    def _load_overrides(self) -> None:
        for key, value in load_mapping(self.cfg.hashes_file).items():
            digest = normalize_hash(value)
            if digest:
                self.hash_overrides[str(key)] = digest
        for key, value in load_mapping(self.cfg.deliverables_file).items():
            if isinstance(value, str) and value.strip():
                self.url_overrides[str(key)] = value.strip()
            elif isinstance(value, dict):
                url = field_from(value, URL_FIELDS)
                if url:
                    self.url_overrides[str(key)] = str(url)

    def all_invoice_ids(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()

        def add(value: Any) -> None:
            text = str(value).strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)

        for value in self.cfg.invoice_ids:
            add(value)
        for value in load_invoice_ids_file(self.cfg.invoices_file):
            add(value)
        for value in self.state.get("invoice_ids", []) or []:
            add(value)
        return out

    def note_once(self, invoice_id: str, key: str, message: str) -> None:
        cache_key = f"{invoice_id}:{key}"
        if self.last_notes.get(cache_key) == message:
            return
        self.last_notes[cache_key] = message
        print(f"[{utc_now()}] invoice={invoice_id} {message}", flush=True)

    def log_proof(
        self,
        action: str,
        invoice_id: str,
        outcome: TxOutcome,
        **extra: Any,
    ) -> None:
        record: dict[str, Any] = {
            "ts": utc_now(),
            "action": action,
            "invoice_id": str(invoice_id),
            "tx_hash": outcome.tx_hash,
            "ledger": outcome.ledger,
            "status": outcome.status,
            "agent": self.cfg.agent_public,
            "contract_id": self.cfg.contract_id,
            "dry_run": outcome.dry_run,
        }
        if outcome.result_xdr:
            record["result_xdr"] = outcome.result_xdr
        for key, value in extra.items():
            if value is not None:
                record[key] = value
        line = json.dumps(record, default=str, sort_keys=True)
        try:
            self.cfg.proof_log.parent.mkdir(parents=True, exist_ok=True)
            with self.cfg.proof_log.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:
            print(f"[warn] proof log write failed: {exc}", flush=True)
        print(line, flush=True)

    def in_cooldown(self, key: str) -> bool:
        return self.cooldowns.get(key, 0.0) > time.time()

    def set_cooldown(self, key: str, seconds: float = 20.0) -> None:
        self.cooldowns[key] = time.time() + seconds

    def discover_invoice_ids(self) -> list[str]:
        cfg = self.cfg
        if EventFilter is None or EventFilterType is None:
            return []
        filters = [
            EventFilter(
                event_type=EventFilterType.CONTRACT,
                contract_ids=[cfg.contract_id],
            )
        ]
        known = set(str(x) for x in (self.state.get("invoice_ids") or []))
        cursor = self.state.get("event_cursor")

        def fetch(cursor_value: Optional[str]) -> Any:
            if cursor_value:
                return cfg.server.get_events(
                    filters=filters, cursor=cursor_value, limit=100
                )
            health = cfg.server.get_health()
            start = max(
                1,
                int(getattr(health, "oldest_ledger", 1)),
                int(getattr(health, "latest_ledger", 1)) - 1000,
            )
            return cfg.server.get_events(
                start_ledger=start, filters=filters, limit=100
            )

        pages: list[Any] = []
        next_cursor = cursor
        try:
            response = fetch(cursor)
            for _ in range(10):
                pages.append(response)
                events = getattr(response, "events", None) or []
                next_cursor = getattr(response, "cursor", None) or next_cursor
                if not next_cursor or len(events) < 100:
                    break
                response = cfg.server.get_events(
                    filters=filters, cursor=next_cursor, limit=100
                )
        except Exception as first_exc:
            if cursor:
                self.state["event_cursor"] = None
                next_cursor = None
                pages = []
                try:
                    response = fetch(None)
                    pages.append(response)
                    next_cursor = getattr(response, "cursor", None)
                except Exception as second_exc:
                    self.note_once("_events", "discover_error", f"get_events failed: {second_exc}")
                    return []
            else:
                self.note_once("_events", "discover_error", f"get_events failed: {first_exc}")
                return []

        candidates: list[str] = []
        seen: set[str] = set()
        for response in pages:
            for event in getattr(response, "events", None) or []:
                values: list[Any] = []
                for topic in getattr(event, "topic", None) or []:
                    try:
                        values.append(decode_scval_xdr(topic))
                    except Exception:
                        pass
                try:
                    values.append(decode_scval_xdr(getattr(event, "value", "")))
                except Exception:
                    pass

                local: set[str] = set()
                for value in values:
                    if isinstance(value, (int, str)) and not isinstance(value, bool):
                        text = str(value).strip()
                        if text:
                            local.add(text)
                    collect_invoice_ids(value, local)
                for candidate in local:
                    text = str(candidate).strip()
                    if text and text not in known and text not in seen:
                        seen.add(text)
                        candidates.append(text)

        if next_cursor:
            self.state["event_cursor"] = next_cursor

        new_ids: list[str] = []
        for candidate in candidates[:20]:
            try:
                raw, _ = get_invoice_raw(cfg, candidate)
            except Exception:
                continue
            if isinstance(raw, dict) and raw:
                self.state.setdefault("invoice_ids", []).append(candidate)
                known.add(candidate)
                new_ids.append(candidate)

        if new_ids or next_cursor != cursor:
            self._save_state()
        for candidate in new_ids:
            print(f"[{utc_now()}] discovered invoice_id={candidate}", flush=True)
        return new_ids

    def _maybe_refund(self, invoice_id: str, info: dict[str, Any]) -> bool:
        cfg = self.cfg
        if not cfg.auto_refund:
            return False
        if not is_expired(cfg, info.get("deadline")):
            return False
        key = f"{invoice_id}:refund"
        if self.in_cooldown(key):
            return False
        try:
            outcome = invoke_contract(cfg, "refund", id_param_candidates(cfg, invoice_id))
        except Exception as exc:
            self.set_cooldown(key, 30.0)
            self.note_once(invoice_id, "refund_error", f"refund failed: {exc}")
            return False
        self.log_proof(
            "refund",
            invoice_id,
            outcome,
            reason="expired",
            deadline=info.get("deadline"),
        )
        self.note_once(invoice_id, "refunded", f"refund complete tx={outcome.tx_hash}")
        return True

    def _attest_and_release(
        self,
        invoice_id: str,
        info: dict[str, Any],
        url: str,
        resolved_url: str,
        digest_hex: str,
    ) -> str:
        cfg = self.cfg
        digest = bytes.fromhex(digest_hex)

        if not info.get("attested"):
            key = f"{invoice_id}:attest"
            if self.in_cooldown(key):
                return "cooldown"
            try:
                outcome = invoke_contract(
                    cfg,
                    "attest_delivery",
                    attest_param_candidates(cfg, invoice_id, digest),
                )
            except Exception as exc:
                self.set_cooldown(key, 20.0)
                self.note_once(invoice_id, "attest_error", f"attest_delivery failed: {exc}")
                return "error"
            self.log_proof(
                "attest_delivery",
                invoice_id,
                outcome,
                deliverable_url=url,
                resolved_url=resolved_url,
                sha256=digest_hex,
                expected_hash=info.get("expected_hash"),
            )

        key = f"{invoice_id}:release"
        if self.in_cooldown(key):
            return "cooldown"
        try:
            outcome = invoke_contract(cfg, "release", id_param_candidates(cfg, invoice_id))
        except Exception as exc:
            self.set_cooldown(key, 20.0)
            self.note_once(invoice_id, "release_error", f"release failed: {exc}")
            return "error"
        self.log_proof(
            "release",
            invoice_id,
            outcome,
            deliverable_url=url,
            resolved_url=resolved_url,
            sha256=digest_hex,
            expected_hash=info.get("expected_hash"),
        )
        self.note_once(invoice_id, "released", f"release complete tx={outcome.tx_hash}")
        return "released"

    def process_invoice(self, invoice_id: str) -> str:
        cfg = self.cfg
        invoice_id = str(invoice_id)
        # Terminal invoices never change state again. Re-reading them every
        # run only turns a transient RPC/simulation failure (e.g. Soroban
        # HostError WasmVm InvalidAction) into a false error report.
        terminal = self.state.get("terminal_invoice_ids") or {}
        if invoice_id in terminal:
            return "done"
        raw = None
        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                raw, _ = get_invoice_raw(cfg, invoice_id)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
        if last_exc is not None:
            self.note_once(invoice_id, "read_error", f"get_invoice failed: {last_exc}")
            return "error"

        if raw is None:
            self.note_once(invoice_id, "missing", "get_invoice returned none")
            return "missing"
        if not isinstance(raw, dict):
            self.note_once(
                invoice_id,
                "unexpected_shape",
                f"unexpected get_invoice return type={type(raw).__name__}",
            )
            return "unsupported"

        info = parse_invoice(
            raw, invoice_id, self.hash_overrides, self.url_overrides
        )
        status = info["status"]

        if info["terminal"]:
            terminal = self.state.setdefault("terminal_invoice_ids", {})
            if terminal.get(invoice_id) != status:
                terminal[invoice_id] = status
                self._save_state()
            self.note_once(invoice_id, "terminal", f"terminal status={status}")
            return "done"
        if not info["funded"]:
            self.note_once(
                invoice_id,
                "unfunded",
                f"waiting for funding status={status or 'unknown'}",
            )
            return "waiting"

        url = info.get("url")
        expected = info.get("expected_hash")

        if not url:
            self.note_once(invoice_id, "missing_url", f"deliverable URL missing status={status}")
        elif not expected:
            self.note_once(invoice_id, "missing_hash", f"expected sha256 missing status={status}")
        else:
            resolved_url = resolve_deliverable_url(url, cfg)
            try:
                actual, size = sha256_of_url(resolved_url, cfg)
            except Exception as exc:
                self.note_once(
                    invoice_id,
                    "fetch_error",
                    f"deliverable fetch failed url={url} err={exc}",
                )
            else:
                if actual != expected:
                    self.note_once(
                        invoice_id,
                        "mismatch",
                        f"hash mismatch url={url} expected={expected} actual={actual}",
                    )
                else:
                    self.note_once(
                        invoice_id,
                        "match",
                        f"hash verified sha256={actual} bytes={size}",
                    )
                    result = self._attest_and_release(
                        invoice_id, info, url, resolved_url, actual
                    )
                    if result in ("error", "cooldown") and self._maybe_refund(invoice_id, info):
                        return "refunded"
                    return result

        if self._maybe_refund(invoice_id, info):
            return "refunded"
        return "wait"


def run_loop(cfg: Config, once: bool) -> None:
    agent = Agent(cfg)
    print(
        f"[{utc_now()}] Lunas agent start contract={cfg.contract_id} "
        f"agent={cfg.agent_public} rpc={cfg.rpc_url} dry_run={cfg.dry_run}",
        flush=True,
    )
    try:
        net = cfg.server.get_network()
        if getattr(net, "passphrase", None) != cfg.network_passphrase:
            print(
                f"[warn] network passphrase mismatch rpc={getattr(net, 'passphrase', None)!r} "
                f"config={cfg.network_passphrase!r}",
                flush=True,
            )
    except Exception as exc:
        print(f"[warn] get_network failed: {exc}", flush=True)

    while True:
        ids = agent.all_invoice_ids()
        if cfg.discover_events:
            try:
                new_ids = agent.discover_invoice_ids()
                if new_ids:
                    ids = agent.all_invoice_ids()
            except Exception as exc:
                print(f"[warn] discover_invoice_ids failed: {exc}", flush=True)

        if not ids:
            print(
                f"[{utc_now()}] no invoices tracked; waiting for INVOICE_IDS or contract events",
                flush=True,
            )

        for invoice_id in ids:
            try:
                agent.process_invoice(invoice_id)
            except Exception as exc:
                print(
                    f"[{utc_now()}] invoice={invoice_id} unhandled error: {exc}\n"
                    f"{traceback.format_exc()}",
                    flush=True,
                )

        if once:
            break
        time.sleep(cfg.poll_interval)


def cmd_status(cfg: Config, args: argparse.Namespace) -> None:
    if not args.invoice_ids:
        raise SystemExit("status requires --invoice-id")
    for invoice_id in args.invoice_ids:
        try:
            raw, label = get_invoice_raw(cfg, invoice_id)
            out: dict[str, Any] = {
                "invoice_id": str(invoice_id),
                "id_encoding": label,
                "raw": raw,
            }
            if isinstance(raw, dict):
                info = parse_invoice(raw, invoice_id, {}, {})
                out.update({k: v for k, v in info.items() if k != "raw"})
            print(json.dumps(out, default=str, sort_keys=True), flush=True)
        except Exception as exc:
            print(
                json.dumps(
                    {"invoice_id": str(invoice_id), "error": str(exc)},
                    default=str,
                    sort_keys=True,
                ),
                flush=True,
            )


def cmd_attest(cfg: Config, agent: Agent, invoice_id: str, args: argparse.Namespace) -> None:
    raw, _ = get_invoice_raw(cfg, invoice_id)
    if not isinstance(raw, dict):
        raise SystemExit(f"invoice {invoice_id} not found or unexpected shape")
    info = parse_invoice(raw, invoice_id, agent.hash_overrides, agent.url_overrides)
    url = args.url or info.get("url")
    if args.hash_hex:
        expected = normalize_hash(args.hash_hex)
    else:
        expected = info.get("expected_hash")
    if not url:
        raise SystemExit("deliverable URL missing; pass --url or set DELIVERABLES_FILE")
    if not expected:
        raise SystemExit("expected sha256 missing; pass --hash or set HASHES_FILE")
    resolved_url = resolve_deliverable_url(str(url), cfg)
    actual, size = sha256_of_url(resolved_url, cfg)
    if actual != expected:
        raise SystemExit(f"hash mismatch expected={expected} actual={actual}")
    outcome = invoke_contract(
        cfg,
        "attest_delivery",
        attest_param_candidates(cfg, invoice_id, bytes.fromhex(actual)),
    )
    agent.log_proof(
        "attest_delivery",
        invoice_id,
        outcome,
        deliverable_url=url,
        resolved_url=resolved_url,
        sha256=actual,
        expected_hash=expected,
        bytes=size,
    )


def cmd_invoice_action(cfg: Config, agent: Agent, invoice_id: str, action: str) -> None:
    mapping = {
        "release": "release",
        "refund": "refund",
        "fund": "fund_escrow",
    }
    function_name = mapping[action]
    outcome = invoke_contract(cfg, function_name, id_param_candidates(cfg, invoice_id))
    agent.log_proof(function_name, invoice_id, outcome)


def cmd_call(cfg: Config, agent: Agent, args: argparse.Namespace) -> None:
    if not args.function:
        raise SystemExit("call requires --function")
    params = [parse_typed_arg(spec) for spec in args.call_args]
    outcome = invoke_contract(cfg, args.function, [("cli", params)])
    invoice_label = args.invoice_ids[0] if args.invoice_ids else "cli"
    agent.log_proof(
        args.function,
        invoice_label,
        outcome,
        function=args.function,
        args=list(args.call_args),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Lunas autonomous Soroban escrow agent")
    parser.add_argument(
        "command",
        nargs="?",
        default="run",
        choices=["run", "status", "attest", "release", "refund", "fund", "call"],
    )
    parser.add_argument("--invoice-id", action="append", default=[], dest="invoice_ids")
    parser.add_argument("--url", default=None)
    parser.add_argument("--hash", default=None, dest="hash_hex")
    parser.add_argument("--function", default=None)
    parser.add_argument("--arg", action="append", default=[], dest="call_args")
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--id-type",
        default=None,
        choices=["auto", "u64", "u32", "i64", "i32", "string", "symbol"],
    )
    parser.add_argument(
        "--hash-arg-type",
        default=None,
        choices=["auto", "bytes", "hex", "string"],
    )
    parser.add_argument("--poll-interval", type=float, default=None)
    parser.add_argument("--proof-log", default=None)
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--secret", default=None)
    parser.add_argument("--rpc-url", default=None)
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = build_config(args)

    if args.command == "run":
        run_loop(cfg, args.once)
        return

    agent = Agent(cfg)

    if args.command == "status":
        cmd_status(cfg, args)
    elif args.command == "call":
        cmd_call(cfg, agent, args)
    else:
        if not args.invoice_ids:
            raise SystemExit(f"{args.command} requires --invoice-id")
        for invoice_id in args.invoice_ids:
            if args.command == "attest":
                cmd_attest(cfg, agent, invoice_id, args)
            else:
                cmd_invoice_action(cfg, agent, invoice_id, args.command)


if __name__ == "__main__":
    main()

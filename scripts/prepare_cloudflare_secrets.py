#!/usr/bin/env python3
"""Prepare the JSON secret bundle consumed by ``wrangler secret bulk``.

Reads the backend ``.env`` file, validates that connection strings no longer
point at Docker-internal hosts, materializes the Firebase service-account JSON
(if only a file path is configured), generates ``INTERNAL_CRON_SECRET`` when
missing, and writes the secret keys to ``secrets/cloudflare-secrets.json``.
Secret values are never printed.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_FILE = ROOT / ".env"
DEFAULT_OUTPUT = ROOT / "secrets" / "cloudflare-secrets.json"

SECRET_KEYS = [
    "DATABASE_URL",
    "REDIS_URL",
    "JWT_SECRET",
    "CORS_ORIGINS",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REDIRECT_URI",
    "RESEND_API_KEY",
    "FROM_EMAIL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "FCM_SERVICE_ACCOUNT_JSON",
    "QF_CLIENT_ID",
    "QF_CLIENT_SECRET",
    "QF_ENV",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "INTERNAL_CRON_SECRET",
]

REQUIRED_KEYS = [
    "DATABASE_URL",
    "REDIS_URL",
    "JWT_SECRET",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "INTERNAL_CRON_SECRET",
]

INTERNAL_HOSTS = {"db", "redis", "minio", "localhost", "127.0.0.1", "::1"}


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def persist_env_value(path: Path, key: str, value: str) -> None:
    """Write a generated value back to ``.env`` so later runs stay stable."""
    if not path.is_file():
        path.write_text(f"{key}={value}\n", encoding="utf-8")
        return
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    replaced = False
    for index, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if stripped.startswith(f"{key}="):
            lines[index] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def resolve_fcm_json(values: dict[str, str], env_file: Path) -> tuple[str, str | None]:
    raw_json = values.get("FCM_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            return "", "FCM_SERVICE_ACCOUNT_JSON is not valid JSON"
        if not isinstance(parsed, dict):
            return "", "FCM_SERVICE_ACCOUNT_JSON must be a JSON object"
        return json.dumps(parsed, separators=(",", ":")), None

    raw_path = values.get("FCM_SERVICE_ACCOUNT_PATH", "").strip()
    if not raw_path:
        return "", "neither FCM_SERVICE_ACCOUNT_JSON nor FCM_SERVICE_ACCOUNT_PATH is set"

    candidates = [Path(raw_path)]
    if not Path(raw_path).is_absolute():
        candidates.append(env_file.parent / raw_path)
    candidates.append(env_file.parent / Path(raw_path).name)
    for candidate in candidates:
        if candidate.is_file():
            try:
                parsed = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                return "", f"could not parse FCM credential file {candidate}: {exc}"
            if not isinstance(parsed, dict):
                return "", f"FCM credential file {candidate} is not a JSON object"
            return json.dumps(parsed, separators=(",", ":")), None
    return "", f"FCM credential file not found: {raw_path}; copy it from the VPS or set FCM_SERVICE_ACCOUNT_JSON"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--force",
        action="store_true",
        help="Write the bundle even when validation reports errors.",
    )
    args = parser.parse_args()

    if not args.env_file.is_file():
        print(f"error: env file not found: {args.env_file}", file=sys.stderr)
        return 1

    values = parse_env_file(args.env_file)
    errors: list[str] = []
    warnings: list[str] = []

    if not values.get("INTERNAL_CRON_SECRET", "").strip():
        generated = secrets.token_urlsafe(48)
        values["INTERNAL_CRON_SECRET"] = generated
        persist_env_value(args.env_file, "INTERNAL_CRON_SECRET", generated)
        print(f"Generated INTERNAL_CRON_SECRET and saved it to {args.env_file}")

    for key in REQUIRED_KEYS:
        if not values.get(key, "").strip():
            errors.append(f"missing required secret {key}")

    database_url = values.get("DATABASE_URL", "")
    parsed_db = urlparse(database_url)
    if parsed_db.hostname in INTERNAL_HOSTS:
        errors.append(
            "DATABASE_URL still points at a Docker-internal/local host "
            f"({parsed_db.hostname}); use the hosted Postgres TLS URL"
        )
    elif parsed_db.scheme.startswith("postgresql") and "sslmode=" not in database_url:
        warnings.append("DATABASE_URL has no sslmode=require parameter; hosted Postgres usually requires TLS")

    redis_url = values.get("REDIS_URL", "")
    parsed_redis = urlparse(redis_url)
    if parsed_redis.hostname in INTERNAL_HOSTS:
        errors.append(
            "REDIS_URL still points at a Docker-internal/local host "
            f"({parsed_redis.hostname}); use the Upstash rediss:// URL"
        )
    elif not redis_url.startswith("rediss://"):
        warnings.append("REDIS_URL should use rediss:// for managed Redis with TLS")

    endpoint = values.get("S3_ENDPOINT_URL", "")
    if "minio" in endpoint or "127.0.0.1" in endpoint or "localhost" in endpoint:
        warnings.append(
            "S3_ENDPOINT_URL in .env still points at local MinIO; the deployed "
            "Worker uses the R2 endpoint configured in wrangler.jsonc"
        )
    if values.get("S3_ACCESS_KEY", "") == "minioadmin":
        errors.append("S3_ACCESS_KEY is still the default MinIO credential")

    cors_origins = values.get("CORS_ORIGINS", "")
    if not cors_origins.strip():
        warnings.append("CORS_ORIGINS is empty; Flutter web clients will be blocked by CORS")
    elif "yourfrontenddomain.com" in cors_origins:
        errors.append("CORS_ORIGINS still contains the placeholder yourfrontenddomain.com")

    fcm_json, fcm_problem = resolve_fcm_json(values, args.env_file)
    if fcm_problem:
        warnings.append(f"FCM push disabled: {fcm_problem}")
        values.pop("FCM_SERVICE_ACCOUNT_JSON", None)
    else:
        values["FCM_SERVICE_ACCOUNT_JSON"] = fcm_json

    if not values.get("RESEND_API_KEY", "").strip():
        warnings.append("RESEND_API_KEY is empty; transactional email will be disabled")

    for warning in warnings:
        print(f"warning: {warning}")
    for error in errors:
        print(f"error: {error}", file=sys.stderr)

    if errors and not args.force:
        print("Not writing secret bundle; fix the errors above or pass --force.", file=sys.stderr)
        return 1

    bundle = {
        key: values[key]
        for key in SECRET_KEYS
        if key in values and values[key].strip()
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
    try:
        args.output.chmod(0o600)
    except OSError:
        pass

    print(f"Wrote {len(bundle)} secrets to {args.output}: {', '.join(sorted(bundle))}")
    print("Upload them with:")
    print(f"  npx wrangler secret bulk {args.output}")
    print("Then delete the temporary file.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

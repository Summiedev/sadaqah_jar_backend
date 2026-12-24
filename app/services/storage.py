"""S3-compatible object storage service.

Supports MinIO, AWS S3, and any S3-compatible backend.
Configuration is read from environment variables.
"""

import os
import logging
from typing import BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, status

logger = logging.getLogger(__name__)


def _get_s3_client():
    """Create and return an S3 client from environment configuration.

    Cloudflare R2 requires SigV4 signatures and ``S3_REGION=auto``; AWS S3 and
    MinIO continue to work with the same client options. Virtual-hosted
    addressing (``bucket.<endpoint>``) is used so presigned URLs hit the bucket
    subdomain the public Internet already resolves for R2/AWS S3.
    """
    return boto3.client(
        "s3",
        endpoint_url=os.getenv("S3_ENDPOINT_URL", ""),
        aws_access_key_id=os.getenv("S3_ACCESS_KEY", ""),
        aws_secret_access_key=os.getenv("S3_SECRET_KEY", ""),
        region_name=os.getenv("S3_REGION", "us-east-1"),
        use_ssl=os.getenv("S3_USE_SSL", "false").lower() == "true",
        config=Config(
            signature_version="s3v4",
            retries={"max_attempts": 3, "mode": "standard"},
            s3={"addressing_style": "virtual"},
        ),
    )


def _get_bucket() -> str:
    bucket = os.getenv("S3_BUCKET", "")
    if not bucket:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="S3_BUCKET is not configured",
        )
    return bucket


def upload_file(
    bucket: str,
    key: str,
    data: BinaryIO,
    content_type: str,
    max_size_bytes: int = 25 * 1024 * 1024,
) -> str:
    """Upload a file to S3-compatible storage.

    Returns the object key (not a full URL).
    """
    s3 = _get_s3_client()
    bucket = bucket or _get_bucket()

    content = data.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="File is empty")
    if len(content) > max_size_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"File exceeds maximum size of {max_size_bytes // (1024 * 1024)} MB",
        )

    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=content,
            ContentType=content_type,
        )
    except ClientError as exc:
        logger.warning("S3 upload failed for key %s: %s", key, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to upload file",
        ) from exc
    except BotoCoreError as exc:
        logger.warning("S3 client upload error for key %s: %s", key, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Storage service unavailable",
        ) from exc

    return key


def delete_file(bucket: str, key: str) -> None:
    """Delete a file from S3-compatible storage."""
    s3 = _get_s3_client()
    bucket = bucket or _get_bucket()

    try:
        s3.delete_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "NoSuchKey":
            logger.warning("S3 delete failed for key %s: %s", key, exc)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to delete file",
            ) from exc
    except BotoCoreError as exc:
        logger.warning("S3 client delete error for key %s: %s", key, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Storage service unavailable",
        ) from exc


def get_presigned_url(bucket: str, key: str, expires_in: int = 3600) -> str:
    """Generate a presigned URL for downloading a file.

    The host that signs and the host the browser later fetches must match,
    because the signature covers the ``Host`` header. With only
    ``S3_ENDPOINT_URL`` set (the default for R2/AWS S3/MinIO) the URL points at
    the bucket subdomain (``<bucket>.<endpoint>``) that R2 serves on the public
    Internet. Set ``S3_PUBLIC_ENDPOINT_URL`` only when objects are served from
    a different public hostname (e.g. an R2 custom domain).
    """
    public_endpoint = os.getenv("S3_PUBLIC_ENDPOINT_URL", "").strip()
    bucket = bucket or _get_bucket()
    if public_endpoint and public_endpoint.rstrip("/") != os.getenv(
        "S3_ENDPOINT_URL", ""
    ).rstrip("/"):
        # Objects at <host>/<key>: the bucket is implied by the hostname.
        s3 = boto3.client(
            "s3",
            endpoint_url=public_endpoint,
            aws_access_key_id=os.getenv("S3_ACCESS_KEY", ""),
            aws_secret_access_key=os.getenv("S3_SECRET_KEY", ""),
            region_name=os.getenv("S3_REGION", "auto"),
            use_ssl=public_endpoint.startswith("https://"),
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )
        params = {"Bucket": bucket, "Key": key}
    else:
        # Virtual-hosted API URL: bucket.<account>.r2.cloudflarestorage.com
        s3 = _get_s3_client()
        params = {
            "Bucket": bucket,
            "Key": key,
            # Keep images/PDFs renderable in an <img>/PDF viewer on mobile.
            "ResponseContentDisposition": "inline",
        }

    try:
        return s3.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expires_in,
        )
    except (ClientError, BotoCoreError) as exc:
        logger.warning("S3 presign failed for key %s: %s", key, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to generate download URL",
        ) from exc


def upload_file_from_path(
    key: str,
    path: str,
    content_type: str = "application/octet-stream",
) -> str:
    """Upload a file from disk using multipart transfer.

    Unlike :func:`upload_file`, this streams the file instead of reading it
    into memory, so it is suited to large artifacts such as database backups.
    Returns the object key.
    """
    s3 = _get_s3_client()
    bucket = _get_bucket()

    try:
        s3.upload_file(path, bucket, key, ExtraArgs={"ContentType": content_type})
    except (ClientError, BotoCoreError) as exc:
        logger.warning("S3 upload failed for key %s: %s", key, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to upload file",
        ) from exc

    return key


def list_objects(prefix: str) -> list[dict]:
    """List objects under ``prefix`` as ``{"key", "last_modified", "size"}``.

    Returns an empty list when the prefix has no objects.
    """
    s3 = _get_s3_client()
    bucket = _get_bucket()

    entries: list[dict] = []
    paginator = s3.get_paginator("list_objects_v2")
    try:
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for item in page.get("Contents", []):
                entries.append(
                    {
                        "key": item["Key"],
                        "last_modified": item["LastModified"],
                        "size": item["Size"],
                    }
                )
    except (ClientError, BotoCoreError) as exc:
        logger.warning("S3 list failed for prefix %s: %s", prefix, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Storage service unavailable",
        ) from exc

    return entries


def file_exists(bucket: str, key: str) -> bool:
    """Check if a file exists in S3-compatible storage."""
    s3 = _get_s3_client()
    bucket = bucket or _get_bucket()

    try:
        s3.head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("NoSuchKey", "404"):
            return False
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Storage service unavailable",
        ) from exc
    except BotoCoreError as exc:
        logger.warning("S3 client head error for key %s: %s", key, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Storage service unavailable",
        ) from exc

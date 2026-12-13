from __future__ import annotations

import asyncio
from typing import Protocol
from urllib.parse import urlsplit

import oss2

from ..config import Settings
from ..errors import ExternalServiceError

PREFIX = "mobile/v1/audio/"


class ObjectStore(Protocol):
    def sign(self, key: str, headers: dict[str, str], seconds: int) -> str: ...
    async def head(self, key: str) -> dict[str, str] | None: ...
    async def delete(self, key: str) -> None: ...


class MobileOSS:
    def __init__(self, settings: Settings):
        endpoint = settings.aliyun_oss_endpoint
        public = settings.aliyun_oss_public_endpoint or endpoint
        region = settings.mobile_oss_region
        bucket = settings.aliyun_oss_bucket
        access = settings.aliyun_access_key_id
        secret = settings.aliyun_access_key_secret
        if not (
            settings.mobile_oss_verified
            and region
            and bucket
            and access
            and secret
            and endpoint
            and public
            and urlsplit(endpoint).scheme == "https"
            and urlsplit(public).scheme == "https"
        ):
            raise ValueError("Verified mobile OSS configuration required")
        auth = oss2.AuthV4(access.get_secret_value(), secret.get_secret_value())
        self.bucket = oss2.Bucket(
            auth, endpoint, bucket, region=region, connect_timeout=10
        )
        self.signer = oss2.Bucket(auth, public, bucket, region=region)
        self.limit = asyncio.Semaphore(2)

    def sign(self, key, headers, seconds):
        if not key.startswith(PREFIX):
            raise ValueError("Invalid prefix")
        return self.signer.sign_url(
            "PUT", key, seconds, headers=headers, slash_safe=True
        )

    async def head(self, key):
        if not key.startswith(PREFIX):
            raise ValueError("Invalid prefix")
        async with self.limit:
            try:
                result = await asyncio.to_thread(self.bucket.head_object, key)
            except oss2.exceptions.NoSuchKey:
                return None
            except oss2.exceptions.OssError as exc:
                if exc.status == 404:
                    return None
                raise
        return {k.lower(): v for k, v in result.headers.items()}

    async def delete(self, key):
        if not key.startswith(PREFIX):
            raise ValueError("Invalid prefix")
        async with self.limit:
            try:
                await asyncio.to_thread(self.bucket.delete_object, key)
            except oss2.exceptions.OssError as exc:
                if exc.status != 404:
                    raise ExternalServiceError(
                        "oss_delete_failed", "删除失败", True
                    ) from exc

    def sign_read(self, key: str) -> str:
        if not key.startswith(PREFIX):
            raise ValueError("Invalid prefix")
        try:
            return self.signer.sign_url("GET", key, 21600, slash_safe=True)
        except oss2.exceptions.OssError as exc:
            raise ExternalServiceError("oss_sign_failed", "无法授权识别", True) from exc

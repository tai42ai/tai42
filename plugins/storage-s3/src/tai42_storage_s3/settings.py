"""S3 backend settings: the ``STORAGE_S3_`` env group.

``bucket`` is the only per-request field; the rest form the connection.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict
from tai42_kit.settings import TaiBaseSettings, settings_cache


class S3Settings(TaiBaseSettings):
    """S3 backend settings, read from the ``STORAGE_S3_`` env prefix."""

    model_config = SettingsConfigDict(env_prefix="STORAGE_S3_")

    bucket: str | None = Field(
        default=None, description="Bucket files are stored in. Required: the first storage call fails when it is unset."
    )
    endpoint: str | None = Field(
        default=None,
        description=(
            "URL of an S3-compatible server; unset uses AWS S3. A value without a scheme gets https, or http when "
            "secure is false."
        ),
    )
    access_key: SecretStr | None = Field(
        default=None, description="S3 access key id; unset uses the standard AWS credential sources."
    )
    secret_key: SecretStr | None = Field(
        default=None, description="S3 secret access key; unset uses the standard AWS credential sources."
    )
    secure: bool = Field(default=True, description="Whether the S3 server is reached over https.")
    region: str = Field(default="us-east-1", description="S3 region.")
    verify_ssl: bool = Field(default=True, description="Whether the S3 server's TLS certificate is verified.")
    connect_timeout: int = Field(default=5, description="Seconds a connect to the S3 server may take.")
    read_timeout: int = Field(default=30, description="Seconds one read from the S3 server may wait.")
    addressing_style: Literal["path", "virtual", "auto"] | None = Field(
        default="auto", description="How the bucket is put into request URLs: path, virtual (as a host name) or auto."
    )
    request_checksum_calculation: Literal["when_supported", "when_required"] | None = Field(
        default=None,
        description=(
            "When uploads send a checksum: when_supported or when_required; unset uses the S3 client's default."
        ),
    )
    checksum_algorithm: Literal["CRC32", "CRC32C", "SHA1", "SHA256", "CRC64NVME"] | None = Field(
        default=None,
        description=(
            "Checksum algorithm sent when deleting files in bulk, which S3 requires; unset uses CRC32. Set one an "
            "S3-compatible server accepts if it refuses CRC32. CRC32C and CRC64NVME need the botocore[crt] extra."
        ),
    )


@settings_cache
def s3_settings() -> S3Settings:
    """Return the cached S3 backend settings."""
    return S3Settings()

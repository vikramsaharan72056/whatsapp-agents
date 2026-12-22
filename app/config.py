"""Runtime configuration.

Every setting is read from the environment (or `.env`) and validated once at
startup, so a missing or malformed value stops the process before it serves a
request instead of failing on the first customer message.
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WhatsAppTransport(StrEnum):
    """Where outbound messages go.

    `meta` calls the WhatsApp Cloud API. `twilio` calls Twilio's WhatsApp API
    (its free Sandbox needs no Meta business account). `console` records
    messages in the database and the log only; it is for local runs and the
    simulator.
    """

    META = "meta"
    TWILIO = "twilio"
    CONSOLE = "console"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "local"
    log_level: str = "INFO"
    database_url: str = "sqlite:///./data/app.db"
    # Postgres connections per instance = pool + overflow. A conversation in
    # progress uses up to 2, so an instance runs (pool + overflow) // 2 - 1
    # conversations at once and queues the rest. Instances x connections must
    # stay below the database's max_connections (25 on Cloud SQL db-f1-micro).
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)

    # --- WhatsApp Cloud API -------------------------------------------------
    whatsapp_transport: WhatsAppTransport = WhatsAppTransport.CONSOLE
    whatsapp_api_base_url: str = "https://graph.facebook.com"
    whatsapp_api_version: str = "v25.0"
    whatsapp_access_token: SecretStr = SecretStr("")
    whatsapp_app_secret: SecretStr = SecretStr("")
    whatsapp_verify_token: SecretStr = SecretStr("")
    # The business number each assistant answers on. Meta identifies the
    # receiving number by its phone_number_id, so routing keys on that. With
    # Twilio it is the WhatsApp number itself, e.g. +14155238886.
    piolet_phone_number_id: str = ""
    doctor_phone_number_id: str = ""
    # --- Twilio (WHATSAPP_TRANSPORT=twilio) ----------------------------------------
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_api_base_url: str = "https://api.twilio.com"
    # The public HTTPS address of this service, as Twilio calls it. Twilio
    # signs that exact URL, and downloads the documents it sends from it.
    public_base_url: str = ""

    # Local media folder the console transport reads "downloaded" media from.
    console_media_dir: Path = Path("./data/media")

    # --- LLM (any OpenAI-compatible endpoint: Ollama, vLLM, OpenAI, ...) -----
    llm_base_url: str = "http://localhost:11434/v1"
    llm_model: str = "qwen2.5:7b"
    llm_api_key: SecretStr = SecretStr("ollama")
    llm_timeout_seconds: float = 60.0
    llm_max_tool_rounds: int = Field(default=5, ge=1, le=10)

    # --- Speech to text ------------------------------------------------------
    speech_model: str = "small"
    speech_device: str = "auto"

    # --- PIOLET ----------------------------------------------------------------
    piolet_catalogue_file: Path = Path("./config/piolet_catalogue.yaml")
    # A quote can be confirmed for this long after it was sent (prices and
    # stock may have moved since). 0 = quotes never expire.
    piolet_quote_valid_hours: int = Field(default=72, ge=0)

    # --- Doctor (exercise 2) ---------------------------------------------------------
    # Which patient gets which approved prescription. Edited by the practice;
    # re-read on every message, so changes apply without a restart.
    prescriptions_file: Path = Path("./config/prescriptions.yaml")
    # Where received lab results are stored for the doctor.
    lab_results_dir: Path = Path("./data/lab_results")
    max_lab_result_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)

    # --- Recovery ------------------------------------------------------------------
    # How often each instance sweeps for messages that were never finished
    # (instance died), stuck sends and retryable failed sends. 0 = off (tests;
    # or run `scripts/recover.py` from a scheduled job instead).
    recovery_interval_seconds: float = Field(default=60, ge=0)
    # A message or send untouched for this long is considered abandoned.
    # Above the slowest normal turn (LLM rounds, transcription).
    recovery_stale_after_seconds: int = Field(default=900, ge=30)
    recovery_max_attempts: int = Field(default=3, ge=1, le=10)

    # --- Observability -----------------------------------------------------------
    sentry_dsn: SecretStr = SecretStr("")

    # --- Build provenance (set by CI) -------------------------------------------
    git_sha: str = ""
    build_time: str = ""

    @model_validator(mode="after")
    def _distinct_business_numbers(self) -> Settings:
        # Routing keys on the receiving number: one number cannot serve both.
        if (
            self.piolet_phone_number_id
            and self.piolet_phone_number_id == self.doctor_phone_number_id
        ):
            raise ValueError("PIOLET_PHONE_NUMBER_ID and DOCTOR_PHONE_NUMBER_ID must differ")
        return self

    @model_validator(mode="after")
    def _meta_transport_needs_credentials(self) -> Settings:
        if self.whatsapp_transport is WhatsAppTransport.META:
            missing = [
                name
                for name, value in (
                    ("WHATSAPP_ACCESS_TOKEN", self.whatsapp_access_token),
                    ("WHATSAPP_APP_SECRET", self.whatsapp_app_secret),
                    ("WHATSAPP_VERIFY_TOKEN", self.whatsapp_verify_token),
                )
                if not value.get_secret_value()
            ]
            if missing:
                raise ValueError(f"WHATSAPP_TRANSPORT=meta requires: {', '.join(missing)}")
            if not (self.piolet_phone_number_id or self.doctor_phone_number_id):
                raise ValueError("Set PIOLET_PHONE_NUMBER_ID and/or DOCTOR_PHONE_NUMBER_ID")
        return self

    @model_validator(mode="after")
    def _twilio_transport_needs_credentials(self) -> Settings:
        if self.whatsapp_transport is WhatsAppTransport.TWILIO:
            missing = [
                name
                for name, value in (
                    ("TWILIO_ACCOUNT_SID", self.twilio_account_sid),
                    ("TWILIO_AUTH_TOKEN", self.twilio_auth_token.get_secret_value()),
                    ("PUBLIC_BASE_URL", self.public_base_url),
                )
                if not value
            ]
            if missing:
                raise ValueError(f"WHATSAPP_TRANSPORT=twilio requires: {', '.join(missing)}")
            if not self.public_base_url.startswith("https://"):
                raise ValueError("PUBLIC_BASE_URL must be an https:// address")
            if not (self.piolet_phone_number_id or self.doctor_phone_number_id):
                raise ValueError("Set PIOLET_PHONE_NUMBER_ID and/or DOCTOR_PHONE_NUMBER_ID")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()

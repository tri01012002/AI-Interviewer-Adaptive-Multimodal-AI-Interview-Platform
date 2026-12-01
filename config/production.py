"""Shared production configuration checks for API and worker entrypoints."""

from config.settings import Settings


class ProductionConfigurationError(RuntimeError):
    """Required production configuration is unsafe or incomplete."""


def validate_production_configuration(settings: Settings) -> None:
    if settings.ENVIRONMENT != "production":
        return
    if settings.DEBUG:
        raise ProductionConfigurationError("DEBUG must be disabled in production")
    if (
        settings.SECRET_KEY == "your-secret-key-change-in-production"
        or len(settings.SECRET_KEY) < 32
    ):
        raise ProductionConfigurationError(
            "Production requires an explicitly configured SECRET_KEY of at least 32 characters"
        )
    if settings.ENABLE_DEV_ADMIN_BOOTSTRAP:
        raise ProductionConfigurationError(
            "ENABLE_DEV_ADMIN_BOOTSTRAP must be disabled in production"
        )
    if not settings.DATABASE_URL.lower().startswith("postgresql"):
        raise ProductionConfigurationError(
            "Production requires a PostgreSQL DATABASE_URL"
        )
    if (
        not settings.RATE_LIMIT_ENABLED
        or settings.RATE_LIMIT_FAIL_OPEN
        or not settings.REDIS_URL.strip()
    ):
        raise ProductionConfigurationError(
            "Production requires Redis-backed rate limits that fail closed "
            "when Redis is unavailable"
        )

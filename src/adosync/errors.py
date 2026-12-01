class AdoSyncError(Exception):
    """Base class for all adosync errors."""


class ConfigError(AdoSyncError):
    """Invalid or incomplete configuration."""


class SecretMissing(AdoSyncError):
    """A secret named in the config could not be found."""


class AdoError(AdoSyncError):
    """An Azure DevOps call failed."""


class AuthError(AdoError):
    """Azure DevOps rejected the credentials (expired or wrongly scoped PAT)."""


class WriteBlocked(AdoSyncError):
    """A request that could change data was stopped before it was sent (read-only audit)."""


class LiveLocked(ConfigError):
    """Live (writing) mode was requested but has not been unlocked."""

from app.core.config import settings
from app.services.storage.base import StorageProvider
from app.services.storage.gcs import GCSStorageProvider

# Singleton instance
_storage_provider: StorageProvider | None = None

def get_storage_provider() -> StorageProvider:
    """Get the unified storage provider.
    Currently hardcoded to use Google Cloud Storage (GCS).
    """
    global _storage_provider

    if _storage_provider is None:
        _storage_provider = GCSStorageProvider(settings.storage.gcp_project_id)

    return _storage_provider

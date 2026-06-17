from abc import ABC, abstractmethod
from typing import Any, List, Optional

class StorageProvider(ABC):
    @abstractmethod
    def get_path_identifier(self, bucket: str, key: str) -> str:
        """Return the URI or path identifier for the resource (e.g. gs://bucket/key or /app/key)."""
        pass

    @abstractmethod
    async def upload_file_from_path(self, source_path: str, bucket: str, key: str) -> None:
        """Upload a file from a local path to storage."""
        pass

    @abstractmethod
    async def download_file(self, bucket: str, key: str, start: Optional[int] = None, end: Optional[int] = None) -> bytes:
        """Download file content as bytes, optionally within a specific byte range."""
        pass

    @abstractmethod
    async def download_file_to_path(self, bucket: str, key: str, destination_path: str) -> None:
        """Download a file from storage directly to a local path."""
        pass

    @abstractmethod
    async def file_exists(self, bucket: str, key: str) -> bool:
        """Check if a file exists in storage."""
        pass

    @abstractmethod
    async def delete_file(self, bucket: str, key: str) -> None:
        """Delete a single file."""
        pass

    @abstractmethod
    async def list_objects(self, bucket: str, prefix: str) -> List[str]:
        """List objects in a bucket with a specific prefix."""
        pass

    @abstractmethod
    async def copy_file(self, source_bucket: str, source_key: str, dest_bucket: str, dest_key: str) -> None:
        """Copy a file from one location to another within the storage system."""
        pass

    async def move_file(self, source_bucket: str, source_key: str, dest_bucket: str, dest_key: str) -> None:
        """Move a file (Copy + Delete). Can be overridden for atomic moves if supported."""
        await self.copy_file(source_bucket, source_key, dest_bucket, dest_key)
        await self.delete_file(source_bucket, source_key)


    @abstractmethod
    def get_file_stream(self, bucket: str, key: str):
        """Return a synchronous file-like object for reading (streaming)."""
        pass

    # --- Resumable Upload Methods ---

    @abstractmethod
    async def initiate_resumable_upload(
        self, bucket: str, key: str, content_type: str, size_bytes: int, origin: Optional[str] = None, client: Optional[Any] = None
    ) -> str:
        """Initiate GCS resumable upload. Returns the resumable session URI."""
        pass

    @abstractmethod
    async def query_resumable_offset(self, resumable_uri: str) -> int:
        """Query GCS for bytes received so far. Returns byte offset (0 if fresh), -1 if already complete."""
        pass

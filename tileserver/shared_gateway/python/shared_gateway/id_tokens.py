from __future__ import annotations

import asyncio
import time

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token


class IDTokenProvider:
    def __init__(self, audience: str, refresh_after_seconds: int = 50 * 60) -> None:
        self.audience = audience
        self.refresh_after_seconds = refresh_after_seconds
        self._token = ""
        self._expiry = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> str:
        async with self._lock:
            now = time.time()
            if self._token and now < self._expiry:
                return self._token

            token = await asyncio.to_thread(
                id_token.fetch_id_token,
                GoogleAuthRequest(),
                self.audience,
            )
            self._token = token
            self._expiry = now + self.refresh_after_seconds
            return token


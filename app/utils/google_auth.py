import httpx
import urllib.parse
from typing import Dict, Any
from app.core.config import settings
from app.core.logging import logger

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

async def get_google_tokens(code: str) -> Dict[str, Any]:
    """Exchange authorization code for access and ID tokens."""
    data = {
        "code": code,
        "client_id": settings.auth.google_client_id,
        "client_secret": settings.auth.google_client_secret,
        "redirect_uri": settings.auth.google_redirect_uri,
        "grant_type": "authorization_code",
    }

    async with httpx.AsyncClient() as client:
        response = await client.post(GOOGLE_TOKEN_URL, data=data)
        if response.status_code != 200:
            logger.error(f"google_token_exchange_failed: {response.text}")
            raise ValueError("Failed to exchange code for tokens")
        return response.json()

async def get_google_user_info(access_token: str) -> Dict[str, Any]:
    """Get user profile information from Google."""
    headers = {"Authorization": f"Bearer {access_token}"}

    async with httpx.AsyncClient() as client:
        response = await client.get(GOOGLE_USERINFO_URL, headers=headers)
        if response.status_code != 200:
            logger.error(f"google_userinfo_fetch_failed: {response.text}")
            raise ValueError("Failed to fetch user info from Google")
        return response.json()

def get_google_auth_url(state: str) -> str:
    """Generate the Google OAuth authorization URL."""
    params = {
        "client_id": settings.auth.google_client_id,
        "redirect_uri": settings.auth.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "offline",
        "prompt": "select_account",
    }
    encoded_params = urllib.parse.urlencode(params)
    return f"https://accounts.google.com/o/oauth2/v2/auth?{encoded_params}"

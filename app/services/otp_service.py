import secrets
import hmac
import hashlib
from app.core.config import settings
from app.core.redis import get_redis_client
from app.core.logging import logger

OTP_TTL = 300  # 5 minutes
OTP_COOLDOWN = 60  # 60 seconds
OTP_LENGTH = 6

class OTPService:
    def __init__(self):
        self.redis = get_redis_client(async_mode=True)
        self.secret = settings.auth.jwt_secret_key.encode('utf-8')

    def generate_otp(self) -> str:
        """Generate a cryptographically secure 6-digit OTP."""
        return "".join(secrets.choice("0123456789") for _ in range(OTP_LENGTH))

    def _hash_otp(self, otp: str) -> str:
        """Hash the OTP using HMAC-SHA256."""
        return hmac.new(self.secret, otp.encode('utf-8'), hashlib.sha256).hexdigest()

    def _get_redis_key(self, email: str, purpose: str) -> str:
        return f"otp:{email}:{purpose}"

    def _get_cooldown_key(self, email: str, purpose: str) -> str:
        return f"otp_cooldown:{email}:{purpose}"

    async def save_otp(self, email: str, otp: str, purpose: str = "login") -> None:
        """Hash and save the OTP to Redis with a TTL and set a resend cooldown."""
        hashed_otp = self._hash_otp(otp)
        key = self._get_redis_key(email, purpose)
        cooldown_key = self._get_cooldown_key(email, purpose)
        
        # Set OTP and cooldown
        await self.redis.set(key, hashed_otp, ex=OTP_TTL)
        await self.redis.set(cooldown_key, "1", ex=OTP_COOLDOWN)
        
        logger.info(f"OTP generated for {email} (purpose: {purpose})")

    async def get_cooldown(self, email: str, purpose: str) -> int:
        """Check if a resend cooldown is active. Returns remaining seconds or 0."""
        cooldown_key = self._get_cooldown_key(email, purpose)
        ttl = await self.redis.ttl(cooldown_key)
        return max(0, ttl)

    async def verify_otp(self, email: str, otp: str, purpose: str = "login") -> bool:
        """Verify the provided OTP against the stored hash."""
        key = self._get_redis_key(email, purpose)
        stored_hash = await self.redis.get(key)

        if not stored_hash:
            logger.warning(f"OTP verification failed for {email}: No OTP found or expired")
            return False

        input_hash = self._hash_otp(otp)

        # Constant-time comparison to prevent timing attacks
        if hmac.compare_digest(stored_hash, input_hash):
            # Delete OTP after successful verification to prevent replay
            await self.redis.delete(key)
            logger.info(f"OTP verified successfully for {email}")
            return True

        logger.warning(f"OTP verification failed for {email}: Invalid code")
        return False

otp_service = OTPService()

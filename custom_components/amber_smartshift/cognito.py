"""Pure-Python async AWS Cognito SRP and token refresh client (zero extra dependencies)."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import secrets
import time
from typing import TYPE_CHECKING, Any

try:
    import aiohttp
except ImportError:  # pragma: no cover - fallback for standalone CLI without aiohttp
    aiohttp = None  # type: ignore[assignment]

if TYPE_CHECKING:
    import aiohttp

from .const import (
    COGNITO_CLIENT_ID,
    COGNITO_IDP_URL,
    COGNITO_USER_POOL_ID,
)

# Standard AWS Cognito 3072-bit SRP prime (RFC 5054 Group 15)
RFC5054_3072_N_HEX = (
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
    "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
    "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3D"
    "C2007CB8A163BF0598DA48361C55D39A69163FA8FD24CF5F"
    "83655D23DCA3AD961C62F356208552BB9ED529077096966D"
    "670C354E4ABC9804F1746C08CA18217C32905E462E36CE3B"
    "E39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9"
    "DE2BCBF6955817183995497CEA956AE515D2261898FA0510"
    "15728E5A8AAAC42DAD33170D04507A33A85521ABDF1CBA64"
    "ECFB850458DBEF0A8AEA71575D060C7DB3970F85A6E1E4C7"
    "ABF5AE8CDB0933D71E8C94E04A25619DCEE3D2261AD2EE6B"
    "F12FFA06D98A0864D87602733EC86A64521F2B18177B200C"
    "BBE117577A615D6C770988C0BAD946E208E24FA074E5AB31"
    "43DB5BFCE0FD108E4B82D120A93AD2CAFFFFFFFFFFFFFFFF"
)

SRP_N = int(RFC5054_3072_N_HEX, 16)
SRP_G = 2
INFO_BITS = bytearray(b"Caldera Derived Key\x01")

MONTH_NAMES = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]
WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class CognitoAuthError(Exception):
    """Raised when Cognito authentication fails."""


class CognitoChallengeRequired(Exception):
    """Raised when an MFA / OTP challenge is required to complete sign-in."""

    def __init__(
        self,
        challenge_name: str,
        session: str,
        challenge_parameters: dict[str, Any],
    ) -> None:
        super().__init__(f"Challenge required: {challenge_name}")
        self.challenge_name = challenge_name
        self.session = session
        self.challenge_parameters = challenge_parameters


@dataclass
class CognitoTokens:
    """Container for Cognito JWT tokens."""

    id_token: str
    access_token: str
    refresh_token: str
    expires_at: float

    def is_expired(self, leeway_seconds: int = 300) -> bool:
        """Return True if id_token is expired or within leeway_seconds of expiry."""
        return time.time() >= (self.expires_at - leeway_seconds)

    def to_dict(self) -> dict[str, Any]:
        """Serialize token state for Home Assistant ConfigEntry storage."""
        return {
            "id_token": self.id_token,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_expires_at": self.expires_at,
        }


def _pad_hex(long_int_or_hex: int | str) -> str:
    """Convert int or hex string to Cognito's signed two's-complement padded hex."""
    if isinstance(long_int_or_hex, int):
        hash_str = f"{long_int_or_hex:x}"
    else:
        hash_str = long_int_or_hex
    if len(hash_str) % 2 == 1:
        hash_str = f"0{hash_str}"
    elif hash_str[0].upper() in "89ABCDEF":
        hash_str = f"00{hash_str}"
    return hash_str


def _hex_to_bytes(hex_str: str) -> bytes:
    return bytes.fromhex(_pad_hex(hex_str))


def _hash_sha256(buf: bytes) -> str:
    digest = hashlib.sha256(buf).hexdigest()
    return ("0" * (64 - len(digest))) + digest


def _compute_k() -> int:
    k_hex = _hash_sha256(bytes.fromhex(_pad_hex(RFC5054_3072_N_HEX) + _pad_hex("02")))
    return int(k_hex, 16)


SRP_K = _compute_k()


def _compute_hkdf(ikm: bytes, salt: bytes) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, bytes(INFO_BITS), hashlib.sha256).digest()[:16]


def _format_cognito_timestamp(now: datetime | None = None) -> str:
    """Format UTC timestamp exactly as required by Cognito: 'Sun Dec 20 11:45:03 UTC 2026'."""
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    wday = WEEKDAY_NAMES[dt.weekday()]
    mon = MONTH_NAMES[dt.month - 1]
    # Note: Day of month is NOT zero-padded in AWS Cognito's date format
    return f"{wday} {mon} {dt.day} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d} UTC {dt.year}"


def _decode_jwt_exp(jwt_token: str, default_ttl: int = 3600) -> float:
    """Decode 'exp' claim from JWT payload without external libraries."""
    try:
        parts = jwt_token.split(".")
        if len(parts) >= 2:
            payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
            if "exp" in payload:
                return float(payload["exp"])
    except Exception:
        pass
    return time.time() + default_ttl


class AmberCognitoClient:
    """Async AWS Cognito User Pool client for Amber Electric."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        user_pool_id: str = COGNITO_USER_POOL_ID,
        client_id: str = COGNITO_CLIENT_ID,
        tokens: CognitoTokens | None = None,
    ) -> None:
        self._session = session
        self._user_pool_id = user_pool_id
        self._pool_name = user_pool_id.split("_", 1)[1]
        self._client_id = client_id
        self.tokens: CognitoTokens | None = tokens

    async def _cognito_rpc(self, target: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/x-amz-json-1.1",
            "X-Amz-Target": f"AWSCognitoIdentityProviderService.{target}",
        }
        timeout_arg = (
            aiohttp.ClientTimeout(total=25) if aiohttp is not None else 25
        )
        async with self._session.post(
            COGNITO_IDP_URL,
            data=json.dumps(payload),
            headers=headers,
            timeout=timeout_arg,
        ) as resp:
            text = await resp.text()
            try:
                data = json.loads(text) if text else {}
            except json.JSONDecodeError as err:
                raise CognitoAuthError(f"Invalid Cognito response ({resp.status})") from err

            if resp.status != 200:
                err_type = data.get("__type", "UnknownError").split("#")[-1]
                msg = data.get("message") or data.get("Message") or text
                raise CognitoAuthError(f"{err_type}: {msg}")
            return data

    def _parse_auth_result(
        self, auth_result: dict[str, Any], existing_refresh_token: str = ""
    ) -> CognitoTokens:
        id_token = auth_result["IdToken"]
        access_token = auth_result.get("AccessToken", "")
        refresh_token = auth_result.get("RefreshToken") or existing_refresh_token
        expires_in = int(auth_result.get("ExpiresIn", 3600))
        expires_at = _decode_jwt_exp(id_token, default_ttl=expires_in)
        self.tokens = CognitoTokens(
            id_token=id_token,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
        )
        return self.tokens

    async def async_authenticate(self, email: str, password: str) -> CognitoTokens:
        """Authenticate with email + password via Cognito USER_SRP_AUTH."""
        small_a = secrets.randbits(1024) % SRP_N
        large_a = pow(SRP_G, small_a, SRP_N)
        if large_a % SRP_N == 0:
            raise CognitoAuthError("Illegal SRP_A value")

        init_resp = await self._cognito_rpc(
            "InitiateAuth",
            {
                "AuthFlow": "USER_SRP_AUTH",
                "ClientId": self._client_id,
                "AuthParameters": {
                    "USERNAME": email,
                    "SRP_A": f"{large_a:x}",
                },
            },
        )

        if "AuthenticationResult" in init_resp:
            return self._parse_auth_result(init_resp["AuthenticationResult"])

        if init_resp.get("ChallengeName") != "PASSWORD_VERIFIER":
            raise CognitoChallengeRequired(
                init_resp.get("ChallengeName", "UNKNOWN"),
                init_resp.get("Session", ""),
                init_resp.get("ChallengeParameters", {}),
            )

        params = init_resp["ChallengeParameters"]
        user_id_for_srp = params["USER_ID_FOR_SRP"]
        salt_hex = params["SALT"]
        srp_b = int(params["SRP_B"], 16)
        secret_block_b64 = params["SECRET_BLOCK"]

        if srp_b % SRP_N == 0:
            raise CognitoAuthError("Invalid server SRP_B value")

        u_hex = _hash_sha256(_hex_to_bytes(f"{large_a:x}") + _hex_to_bytes(f"{srp_b:x}"))
        u_val = int(u_hex, 16)
        if u_val == 0:
            raise CognitoAuthError("Invalid SRP u value")

        user_pass = f"{self._pool_name}{user_id_for_srp}:{password}".encode("utf-8")
        user_pass_hash = _hash_sha256(user_pass)
        x_hex = _hash_sha256(_hex_to_bytes(salt_hex) + bytes.fromhex(user_pass_hash))
        x_val = int(x_hex, 16)

        g_mod_pow_xn = pow(SRP_G, x_val, SRP_N)
        int_val2 = (srp_b - SRP_K * g_mod_pow_xn) % SRP_N
        s_val = pow(int_val2, small_a + u_val * x_val, SRP_N)

        hkdf_key = _compute_hkdf(_hex_to_bytes(f"{s_val:x}"), _hex_to_bytes(u_hex))
        timestamp = _format_cognito_timestamp()
        secret_block_bytes = base64.b64decode(secret_block_b64)

        msg = (
            self._pool_name.encode("utf-8")
            + user_id_for_srp.encode("utf-8")
            + secret_block_bytes
            + timestamp.encode("utf-8")
        )
        signature = base64.b64encode(
            hmac.new(hkdf_key, msg, hashlib.sha256).digest()
        ).decode("utf-8")

        challenge_resp = await self._cognito_rpc(
            "RespondToAuthChallenge",
            {
                "ChallengeName": "PASSWORD_VERIFIER",
                "ClientId": self._client_id,
                "ChallengeResponses": {
                    "USERNAME": user_id_for_srp,
                    "PASSWORD_CLAIM_SECRET_BLOCK": secret_block_b64,
                    "TIMESTAMP": timestamp,
                    "PASSWORD_CLAIM_SIGNATURE": signature,
                },
            },
        )

        if "AuthenticationResult" in challenge_resp:
            return self._parse_auth_result(challenge_resp["AuthenticationResult"])

        raise CognitoChallengeRequired(
            challenge_resp.get("ChallengeName", "UNKNOWN"),
            challenge_resp.get("Session", ""),
            challenge_resp.get("ChallengeParameters", {}),
        )

    async def async_respond_to_mfa_challenge(
        self,
        challenge_name: str,
        session: str,
        username: str,
        code: str,
    ) -> CognitoTokens:
        """Complete an SMS_MFA, SOFTWARE_TOKEN_MFA, EMAIL_OTP, or CUSTOM_CHALLENGE step."""
        answer_key_map = {
            "SMS_MFA": "SMS_MFA_CODE",
            "SOFTWARE_TOKEN_MFA": "SOFTWARE_TOKEN_MFA_CODE",
            "EMAIL_OTP": "EMAIL_OTP_CODE",
            "CUSTOM_CHALLENGE": "ANSWER",
        }
        answer_key = answer_key_map.get(challenge_name, "ANSWER")
        resp = await self._cognito_rpc(
            "RespondToAuthChallenge",
            {
                "ChallengeName": challenge_name,
                "ClientId": self._client_id,
                "Session": session,
                "ChallengeResponses": {
                    "USERNAME": username,
                    answer_key: code.strip(),
                },
            },
        )
        if "AuthenticationResult" not in resp:
            raise CognitoAuthError(
                f"Unexpected follow-up challenge: {resp.get('ChallengeName')}"
            )
        return self._parse_auth_result(resp["AuthenticationResult"])

    async def async_refresh_tokens(self) -> CognitoTokens:
        """Refresh idToken using stored refreshToken via REFRESH_TOKEN_AUTH."""
        if not self.tokens or not self.tokens.refresh_token:
            raise CognitoAuthError("No refresh token available")
        resp = await self._cognito_rpc(
            "InitiateAuth",
            {
                "AuthFlow": "REFRESH_TOKEN_AUTH",
                "ClientId": self._client_id,
                "AuthParameters": {
                    "REFRESH_TOKEN": self.tokens.refresh_token,
                },
            },
        )
        if "AuthenticationResult" not in resp:
            raise CognitoAuthError("Token refresh did not return AuthenticationResult")
        return self._parse_auth_result(
            resp["AuthenticationResult"],
            existing_refresh_token=self.tokens.refresh_token,
        )

    async def async_get_valid_id_token(
        self,
        email: str | None = None,
        password: str | None = None,
    ) -> tuple[str, bool]:
        """Return (valid_id_token, refreshed_flag)."""
        if self.tokens and not self.tokens.is_expired():
            return self.tokens.id_token, False

        if self.tokens and self.tokens.refresh_token:
            try:
                refreshed = await self.async_refresh_tokens()
                return refreshed.id_token, True
            except CognitoAuthError:
                if not (email and password):
                    raise

        if email and password:
            fresh = await self.async_authenticate(email, password)
            return fresh.id_token, True

        raise CognitoAuthError("Token expired and no refresh credentials available")

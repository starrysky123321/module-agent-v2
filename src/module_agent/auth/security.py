"""Password hashing and narrowly scoped HS256 access tokens."""
import base64
import binascii
import hashlib
import hmac
import json
import os
import time


class InvalidTokenError(ValueError):
    """The access token is invalid or expired."""


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, salt_hex, digest_hex = encoded.split('$')
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(digest_hex)
        if algorithm != 'scrypt' or len(salt) != 16 or len(expected) != 64:
            return False
        actual = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _decode(data: str) -> bytes:
    return base64.b64decode(data + '=' * (-len(data) % 4), altchars=b'-_', validate=True)


def validate_jwt_secret(production: bool) -> None:
    if production and len(os.environ.get('MODULE_AGENT_JWT_SECRET', '').strip()) < 32:
        raise RuntimeError('MODULE_AGENT_JWT_SECRET must contain at least 32 characters in production')


def _secret() -> str:
    return os.environ.get('MODULE_AGENT_JWT_SECRET') or 'module-agent-development-only-secret-change-me'


def create_access_token(user_id: str, username: str) -> str:
    now = int(time.time())
    header = _encode(json.dumps({'alg': 'HS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
    payload = _encode(json.dumps({'sub': user_id, 'username': username, 'iat': now, 'exp': now + 86400}, separators=(',', ':')).encode())
    message = f'{header}.{payload}'
    signature = hmac.new(_secret().encode(), message.encode(), hashlib.sha256).digest()
    return f'{message}.{_encode(signature)}'


def decode_access_token(token: str) -> dict:
    try:
        header, payload, signature = token.split('.')
        message = f'{header}.{payload}'.encode('ascii')
        expected = hmac.new(_secret().encode(), message, hashlib.sha256).digest()
        if not hmac.compare_digest(_decode(signature), expected):
            raise ValueError('signature')
        metadata = json.loads(_decode(header))
        claims = json.loads(_decode(payload))
        if not isinstance(metadata, dict) or metadata.get('alg') != 'HS256':
            raise ValueError('algorithm')
        if not isinstance(claims, dict) or not isinstance(claims.get('sub'), str) or not claims['sub'] or not isinstance(claims.get('username'), str):
            raise ValueError('claims')
        if type(claims.get('exp')) is not int or type(claims.get('iat')) is not int or claims['exp'] <= time.time():
            raise ValueError('expiration')
        return claims
    except (ValueError, TypeError, UnicodeError, binascii.Error, json.JSONDecodeError) as exc:
        raise InvalidTokenError('Invalid or expired access token') from exc

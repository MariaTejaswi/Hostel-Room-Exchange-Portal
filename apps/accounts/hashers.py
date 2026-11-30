from django.contrib.auth.hashers import PBKDF2PasswordHasher


class RoomLoopPBKDF2PasswordHasher(PBKDF2PasswordHasher):
    """
    OWASP-compliant PBKDF2-HMAC-SHA256 hasher tuned for responsive web logins.

    Django 5.2 raises default PBKDF2 iterations to 1,000,000 (~1.0s locally and
    multi-second latency on shared cloud vCPUs). Using 310,000 iterations cuts
    authentication CPU time by ~3x while automatically upgrading existing hashes
    on login and remaining compatible with PBKDF2-SHA256 verification.
    """

    iterations = 310_000

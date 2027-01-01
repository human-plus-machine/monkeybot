from __future__ import annotations

DENIED_HOME_SUBDIRS: tuple[str, ...] = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".config/gcloud",
    ".monkeybot",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Messages",
    "Library/Mail",
    "Library/Application Support/MobileSync",
    "Library/Application Support/com.apple.TCC",
    "Library/Group Containers",
    "Library/Containers/com.apple.Safari",
    "Library/Safari",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Monkeybot",
)

DENIED_BASENAMES_ANYWHERE: frozenset[str] = frozenset(
    d for d in DENIED_HOME_SUBDIRS if "/" not in d
)

DENIED_FILENAME_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "*.p12",
    "*.keychain*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials",
    "credentials.json",
    "*.mobileprovision",
)


def credential_name_rules() -> tuple[tuple[str, ...], tuple[str, ...]]:
    return tuple(sorted(DENIED_BASENAMES_ANYWHERE)), DENIED_FILENAME_PATTERNS

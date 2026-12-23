"""Where the Qobuz user name, password and session token are kept, always encrypted.

keyring  the desktop keyring (Secret Service), encrypted with the login password
eyaml    ~/.config/qobuz-drop/credentials.eyaml in hiera-eyaml's PKCS7 format. Its
         private key lies beside it (0600), so this protects copies and backups of
         the file, not against someone who can read the whole home folder
opsenv   optional, for people who run that credential shell: only offered when
         "opsenv_path" is set in config.json. Uses its private profile and lib/store.rb

Values travel through pipes or D-Bus, never through arguments or plain files.
"""

import base64
import functools
import json
import os
import re
import subprocess
import uuid
from pathlib import Path

from .core import CONFIG_DIR

EMAIL, PASSWORD, TOKEN = NAMES = ("QOBUZ_EMAIL", "QOBUZ_PASSWORD", "QOBUZ_TOKEN")
LABELS = {"keyring": "desktop keyring", "eyaml": "eyaml file", "opsenv": "opsenv"}


class CredentialError(Exception):
    pass


def available():
    return {"keyring": keyring_available(), "eyaml": eyaml_available(), "opsenv": opsenv_available()}


def effective(setting):
    """The configured store; without a choice the keyring, or eyaml where there is none."""
    return setting if setting in LABELS else "keyring" if keyring_available() else "eyaml"


def load(store):
    """{name: value} of what is stored."""
    return {"keyring": _keyring_load, "eyaml": _eyaml_load, "opsenv": _opsenv_load}[store]()


def save(store, values):
    """Merge values into the store (an empty one removes its name), read back and return everything."""
    if set(values) - set(NAMES) or any("\n" in v for v in values.values()):
        raise CredentialError("not a Qobuz credential")
    back = {"keyring": _keyring_save, "eyaml": _eyaml_save, "opsenv": _opsenv_save}[store](values)
    if any(back.get(name, "") != value for name, value in values.items()):
        raise CredentialError(f"the values did not read back from the {LABELS[store]}")
    return back


# -- desktop keyring -------------------------------------------------------------


def _secret():
    import gi

    gi.require_version("Secret", "1")
    from gi.repository import Secret

    return Secret


def _collection():
    """The default keyring, else the login keyring (some desktops set no default)."""
    secret = _secret()
    service = secret.Service.get_sync(secret.ServiceFlags.LOAD_COLLECTIONS, None)
    found = secret.Collection.for_alias_sync(service, "default", secret.CollectionFlags.LOAD_ITEMS, None)
    if not found:
        found = next((c for c in service.get_collections() if c.get_object_path().endswith("/login")), None)
    return found


@functools.cache
def keyring_available():
    try:
        return _collection() is not None
    except Exception:  # no PyGObject, no libsecret, no D-Bus session or no keyring daemon
        return False


def _keyring(action):
    try:
        secret, collection = _secret(), _collection()
        if collection is None:
            raise CredentialError("no desktop keyring found")
        if collection.get_locked():
            raise CredentialError("the desktop keyring is locked; unlock it and read again")
        schema = secret.Schema.new(
            "qobuz-drop",
            secret.SchemaFlags.NONE,
            {"application": secret.SchemaAttributeType.STRING, "name": secret.SchemaAttributeType.STRING},
        )
        return action(secret, collection, schema)
    except CredentialError:
        raise
    except Exception as exc:
        raise CredentialError(f"desktop keyring: {type(exc).__name__}: {exc}") from None


APPLICATION = "qobuz-drop"


def _items(secret, collection, schema, name):
    flags = secret.SearchFlags.ALL | secret.SearchFlags.LOAD_SECRETS
    return collection.search_sync(schema, {"application": APPLICATION, "name": name}, flags, None)


def _keyring_load():
    def action(*where):
        found = {name: _items(*where, name) for name in NAMES}
        return {name: items[0].get_secret().get_text() for name, items in found.items() if items}

    return _keyring(action)


def _keyring_save(values):
    def action(secret, collection, schema):
        for name, value in values.items():
            if value:
                secret.Item.create_sync(
                    collection,
                    schema,
                    {"application": APPLICATION, "name": name},
                    f"Qobuz Drop: {name}",
                    secret.Value.new(value, -1, "text/plain"),
                    secret.ItemCreateFlags.REPLACE,
                    None,
                )
            else:
                for item in _items(secret, collection, schema, name):
                    item.delete_sync(None)

    _keyring(action)
    return _keyring_load()


# -- eyaml -----------------------------------------------------------------------

EYAML = CONFIG_DIR / "credentials.eyaml"
ENTRY = re.compile(r"^(\w+): ENC\[PKCS7,([A-Za-z0-9+/=]+)\]$", re.M)


def _keys():
    return EYAML.parent / "keys/private_key.pkcs7.pem", EYAML.parent / "keys/public_key.pkcs7.pem"


@functools.cache
def eyaml_available():
    try:
        return subprocess.run(["openssl", "version"], capture_output=True).returncode == 0
    except OSError:
        return False


def _openssl(*args, data=b""):
    try:
        proc = subprocess.run(["openssl", *map(str, args)], input=data, capture_output=True, umask=0o077, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CredentialError(f"openssl did not run: {type(exc).__name__}") from None
    if proc.returncode:
        raise CredentialError(f"openssl {args[0]} failed; wrong or missing key in {EYAML.parent / 'keys'}?")
    return proc.stdout


def _eyaml_load():
    try:
        entries = ENTRY.findall(EYAML.read_text())
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise CredentialError(f"cannot read {EYAML}: {exc.strerror}") from None
    private, public = _keys()
    decrypt = ("smime", "-decrypt", "-binary", "-inform", "DER", "-inkey", private, "-recip", public)
    return {k: _openssl(*decrypt, data=base64.b64decode(v)).decode() for k, v in entries if k in NAMES}


def _eyaml_save(values):
    merged = {k: v for k, v in (_eyaml_load() | values).items() if v}
    private, public = _keys()
    private.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not private.exists():
        subject = ("-subj", "/CN=qobuz-drop", "-days", "36500")
        _openssl("req", "-x509", "-nodes", "-newkey", "rsa:2048", *subject, "-keyout", private, "-out", public)
    encrypt = ("smime", "-encrypt", "-aes256", "-binary", "-outform", "DER", public)
    lines = ["---"]
    for name, value in sorted(merged.items()):
        lines.append(f"{name}: ENC[PKCS7,{base64.b64encode(_openssl(*encrypt, data=value.encode())).decode()}]")
    tmp = EYAML.with_suffix(".new")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, EYAML)
    return _eyaml_load()


# -- opsenv ----------------------------------------------------------------------

PROFILE = "private"
# One line "NAME base64" per stored value; a decryption error fails the whole call.
OPSENV_GET = (
    'names=$(ruby "$STORE_RB" names) || exit 1; for n in '
    + " ".join(NAMES)
    + '; do if grep -q "^$n\\b" <<<"$names"; then v=$(ruby "$STORE_RB" get "$n") || exit 1; '
    + 'printf "%s %s\\n" "$n" "$(printf %s "$v" | base64 -w0)"; fi; done'
)


OPS = ""  # set from "opsenv_path" in config.json


def ops_path():
    return Path(OPS).expanduser()


def opsenv_available():
    if not OPS:
        return False
    ops = ops_path()
    return os.access(ops, os.X_OK) and (ops.parent.parent / "lib/store.rb").is_file()


def _opsenv_load():
    return _opsenv(OPSENV_GET)


def _opsenv_save(values):
    # The user name stays readable, as opsenv does it for all services. One call: entering the shell is slow.
    merge = f'read -r json; printf %s "$json" | ruby "$STORE_RB" merge {PASSWORD} {TOKEN} || exit 1; '
    return _opsenv(merge + OPSENV_GET, json.dumps(values) + "\n")


def _opsenv(script, stdin=""):
    """Run script in opsenv's agent-mode shell (no other secret in its environment)."""
    if not opsenv_available():
        raise CredentialError(f"opsenv not found at {ops_path()}")
    # Started from an ops shell, its variables would keep ops from entering a clean one.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OPSENV", "QOBUZ_"))}
    env["STORE_RB"] = str(ops_path().resolve().parent.parent / "lib/store.rb")
    mark = uuid.uuid4().hex  # the shell may greet on stdout; only what is between the marks counts
    wrapped = f"echo {mark}; ( {script} ); rc=$?; echo {mark}; exit $rc"
    try:
        proc = subprocess.run(
            [str(ops_path()), "-p", PROFILE, "--agent", "bash", "-c", wrapped],
            env=env, input=stdin, capture_output=True, text=True, timeout=180,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CredentialError(f"opsenv did not run: {type(exc).__name__}") from None
    parts = proc.stdout.split(mark)
    if proc.returncode or len(parts) != 3:
        lines = [x for x in proc.stderr.splitlines() if x.startswith(("opsenv", "ops:"))]
        raise CredentialError(lines[-1] if lines else f"opsenv failed (exit {proc.returncode})")
    pairs = (line.split(" ", 1) for line in parts[1].strip().splitlines())
    return {name: base64.b64decode(value).decode() for name, value in pairs}

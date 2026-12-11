#!/usr/bin/env python3
"""Makes a fresh account with an API key on a LOCAL Jiten, for the local test tools.

Registering through the site needs a real reCAPTCHA and an email confirmation, so this writes the
account straight into the local database instead. It only prints SQL; pipe it into psql:

    python3 anki-addon/tools/make_local_account.py anki-addon/local-accounts/a1.json \\
        | docker exec -i jiten-postgres-1 psql -U postgres -d jiten -q -v ON_ERROR_STOP=1

The JSON file it writes ({"api_base", "api_key", "user_id", "username"}) is what the tools read
through JITEN_TEST_ACCOUNT, or from an accounts folder for safety_local.py and fuzz_local.py,
which use one fresh account per scenario and rename used ones to *.used.

The key is hashed the way Jiten's ApiKeyService does it: base64(HMAC-SHA256(pepper, key)), with the
pepper from ApiKey:Pepper, else JwtSettings:Secret. It is read from Shared/sharedsettings.json; if
an appsettings file or environment variable overrides it for your local API, pass --pepper-from.

Local use only. The key is never printed; keep the JSON files out of git (local-accounts/ is
ignored) and never point the tools at the live site.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import hmac
import json
import os
import secrets
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = os.path.dirname(os.path.dirname(HERE))


def pepper_from(settings_path: str) -> str:
    with open(settings_path, encoding="utf-8") as f:
        settings = json.load(f)
    pepper = (settings.get("ApiKey") or {}).get("Pepper") or (settings.get("JwtSettings") or {}).get("Secret")
    if not pepper:
        sys.exit(f"No ApiKey:Pepper or JwtSettings:Secret in {settings_path}")
    return pepper


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("output", help="where to write the account JSON (must not exist yet)")
    parser.add_argument("--api-base", default="http://localhost:5000", help="local API address the tools will call")
    parser.add_argument("--pepper-from", default=os.path.join(DEFAULT_REPO, "Shared", "sharedsettings.json"),
                        help="settings JSON holding the API key pepper")
    args = parser.parse_args()

    if not any(host in args.api_base for host in ("://localhost", "://127.0.0.1", "://[::1]")):
        sys.exit("Refusing: --api-base must be a Jiten running on this computer.")
    if os.path.exists(args.output):
        sys.exit(f"Refusing to overwrite {args.output}")

    pepper = pepper_from(args.pepper_from)
    key = "ak_" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    digest = base64.b64encode(hmac.new(pepper.encode(), key.encode(), hashlib.sha256).digest()).decode()
    user_id = str(uuid.uuid4())
    name = "addon-test-" + secrets.token_hex(3)

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"api_base": args.api_base, "api_key": key, "user_id": user_id, "username": name}, f)

    now = datetime.datetime.now(datetime.timezone.utc)
    expires = now + datetime.timedelta(days=30)
    print(f"""begin;
insert into "user"."AspNetUsers" ("Id","UserName","NormalizedUserName","Email","NormalizedEmail","EmailConfirmed","SecurityStamp","ConcurrencyStamp","PhoneNumberConfirmed","TwoFactorEnabled","LockoutEnabled","AccessFailedCount","CreatedAt","UpdatedAt","TosAcceptedAt")
values ('{user_id}','{name}','{name.upper()}','{name}@example.test','{name.upper()}@EXAMPLE.TEST',true,'{secrets.token_hex(16).upper()}','{uuid.uuid4()}',false,false,true,0,'{now.isoformat()}','{now.isoformat()}','{now.isoformat()}');
insert into "user"."ApiKeys" ("Hash","CreatedAt","ExpiresAt","IsRevoked","UserId")
values ('{digest}','{now.isoformat()}','{expires.isoformat()}',false,'{user_id}');
commit;""")


if __name__ == "__main__":
    main()

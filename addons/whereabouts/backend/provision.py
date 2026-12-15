"""Optional one-time device token provisioning for a fresh install.

The normal path is the UI's ``POST /api/devices`` (returns the raw token exactly once and
never again). This utility is deliberately *not* called at startup, so it can never race
that endpoint; run it manually if you want a device created from the add-on log:

    docker exec <container> python -m backend.provision Mauro
"""
from __future__ import annotations

import logging
import sys

from sqlalchemy import func, select

from .models import Device
from .runtime import Runtime
from .security import generate_token, hash_token

log = logging.getLogger("whereabouts.provision")


async def provision_if_empty(rt: Runtime, names: list[str] | None = None) -> list[str]:
    """Create devices with generated tokens if the devices table is empty.

    Tokens are written to the add-on log **once**. Returns the names provisioned.
    """
    async with rt.session_factory() as session:
        count = (await session.execute(select(func.count(Device.id)))).scalar_one()
        if count:
            return []
        created: list[str] = []
        for name in names or ["Mauro"]:
            token = generate_token()
            session.add(Device(name=name, token_hash=hash_token(token), state="PARKED"))
            log.warning(
                "Provisioned device %r. Ingest Bearer token (store securely, shown once): %s",
                name,
                token,
            )
            created.append(name)
        await session.commit()
        return created


def main() -> None:
    import asyncio
    import logging

    from .config import load_settings
    from .db import run_migrations

    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    run_migrations(settings.db_path)
    rt = Runtime(settings)
    names = sys.argv[1:] or ["Mauro"]

    async def _run() -> list[str]:
        try:
            return await provision_if_empty(rt, names)
        finally:
            await rt.close()

    created = asyncio.run(_run())
    if not created:
        log.info("No devices provisioned: the devices table is not empty")


if __name__ == "__main__":
    main()

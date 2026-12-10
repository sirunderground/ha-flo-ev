"""Standalone check of the integration's API client (no Home Assistant needed).

    pip install aiohttp
    python scripts/check_api.py

Prompts for your FLO email/password (password hidden), then prints what the
integration would see. Nothing is written to disk.
"""

import asyncio
import getpass
import importlib.util
import json
import pathlib
import sys

import aiohttp

API_PATH = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "flo_ev" / "api.py"
spec = importlib.util.spec_from_file_location("flo_api", API_PATH)
flo_api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flo_api)


async def main() -> int:
    user = input("FLO email: ").strip()
    pwd = getpass.getpass("FLO password (hidden): ")
    async with aiohttp.ClientSession() as session:
        api = flo_api.FloApi(session, user, pwd)
        try:
            await api.async_login()
        except flo_api.FloError as err:
            print("LOGIN FAILED:", err)
            return 1
        print("Login OK, refresh token:", "yes" if api.refresh_token else "no")
        for st in await api.async_get_home_stations():
            print(f"- {st.get('model')} ref={st.get('physicalReference')} "
                  f"fw={st.get('firmwareVersion')} conn={st.get('connectionStatus')} "
                  f"evse={(st.get('evse') or {}).get('status')}")
        sessions = await api.async_get_sessions()
        print(f"{len(sessions)} session(s)")
        if sessions:
            print("Latest session keys:", sorted(sessions[0].keys()))
            print(json.dumps({k: sessions[0].get(k) for k in (
                "sessionState", "amperage", "amperageOffer", "voltage", "energyTransferredWh")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

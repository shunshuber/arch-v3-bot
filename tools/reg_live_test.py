# language: Python 3.11, file: tools/reg_live_test.py, target: local / runner
# Fires one real complaint per regulator at the test target and prints the
# verdict. This DOES submit to the authorities - run only when asked.
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import regulators  # noqa: E402

TARGET = "https://t.me/znakomstva_vseyaNR/2139526"
REASON = "drugs"
CODES = sys.argv[1:] or ["ju", "fs", "at", "ch"]


async def main() -> None:
    for code in CODES:
        reg = regulators.REGULATORS[code]
        text = regulators.reg_text(code, TARGET, REASON)
        try:
            ok, err = await regulators.reg_send(code, TARGET, text, REASON)
        except Exception as e:
            ok, err = False, f"{type(e).__name__}: {e}"
        print(f"{code:3s} {reg['l']:18s} "
              f"{'OK' if ok else 'FAIL':4s} {err[:200]}", flush=True)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())

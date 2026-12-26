import argparse
import asyncio
import logging
import shutil

import uvicorn

from .api import create_app
from .config import Settings
from .demo import run_demo
from .service import CallService


def main() -> None:
    parser = argparse.ArgumentParser(prog="voice-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the API and the AudioSocket server")
    demo = commands.add_parser("demo", help="run a simulated call, no keys or Asterisk needed")
    demo.add_argument(
        "--tts",
        choices=("tone", "espeak"),
        default="espeak" if shutil.which("espeak-ng") else "tone",
    )
    demo.add_argument(
        "--openai", action="store_true", help="talk to the real model (needs OPENAI_API_KEY)"
    )
    arguments = parser.parse_args()

    if arguments.command == "demo":
        asyncio.run(run_demo(arguments.tts, live=arguments.openai))
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    settings.check()
    uvicorn.run(create_app(CallService(settings)), host=settings.api_host, port=settings.api_port)


if __name__ == "__main__":
    main()

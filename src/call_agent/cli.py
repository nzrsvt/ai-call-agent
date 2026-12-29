import argparse
import asyncio
import contextlib
import logging
import shutil

import uvicorn

from .api import create_app
from .config import Settings
from .demo import run_campaign_demo, run_demo
from .migrate import migrate
from .service import CallService


def main() -> None:
    parser = argparse.ArgumentParser(prog="call-agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the API and the AudioSocket server")
    voice = "espeak" if shutil.which("espeak-ng") else "tone"
    for name, text in (
        ("demo", "run one simulated call, no keys or phone system needed"),
        ("campaign-demo", "call a list of simulated people and watch it in the browser"),
    ):
        demo = commands.add_parser(name, help=text)
        demo.add_argument("--tts", choices=("tone", "espeak"), default=voice)
        demo.add_argument(
            "--openai", action="store_true", help="talk to the real model (needs OPENAI_API_KEY)"
        )
    arguments = parser.parse_args()

    if arguments.command != "serve":
        run = run_demo if arguments.command == "demo" else run_campaign_demo
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(run(arguments.tts, live=arguments.openai))
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    settings.check()
    migrate(settings.database_url)
    from .worker import CeleryJobs  # reads the settings, which only a server has

    service = CallService(settings, jobs=CeleryJobs())
    uvicorn.run(create_app(service), host=settings.api_host, port=settings.api_port)


if __name__ == "__main__":
    main()

import argparse
import json
from typing import List, Optional


def main(argv: Optional[List[str]] = None) -> None:
    parser = argparse.ArgumentParser(prog="menuyield")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the API server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")

    commands.add_parser("keygen", help="generate an Ed25519 signing keypair for ONDC registry onboarding")

    args = parser.parse_args(argv)
    if args.command == "serve":
        import uvicorn

        uvicorn.run("menuyield.main:app", host=args.host, port=args.port, reload=args.reload)
    elif args.command == "keygen":
        from menuyield.ondc.signing import generate_keypair

        print(json.dumps(generate_keypair(), indent=2))


if __name__ == "__main__":
    main()

"""Provider CLI behavior used to exercise the real host's watchdog."""

import json
import os
import signal
import sys
import time
from pathlib import Path

root = Path(__file__).resolve().parent
args = sys.argv[1:]
name = Path(sys.argv[0]).name
mode = (root / "behavior").read_text() if (root / "behavior").exists() else ""


def record():
    (root / "pid").write_text(str(os.getpid()))
    with (root / "calls").open("a") as file:
        file.write(json.dumps(args) + "\n")


if args == ["--version"]:
    print("cloudflared version 2025.4.0" if name == "cloudflared" else "1.80.0")
elif name == "cloudflared":
    record()
    assert "AGENT_TOKEN" not in os.environ and "PERSONAL_AGENT_TOKEN" not in os.environ
    assert "DEEPSEEK_API_KEY" not in os.environ and "HTTPS_PROXY" not in os.environ
    pipe = Path(args[args.index("--logfile") + 1])
    assert pipe.is_fifo()
    with pipe.open("a") as log:
        if args[-1] == "run":
            token = os.environ["TUNNEL_TOKEN"]
            assert token not in " ".join(args)
            print(f"test credential {token}", file=log, flush=True)
            if mode == "bad-token":
                print("Provided Tunnel token is not valid", file=log, flush=True)
                sys.exit(1)
            print("Registered tunnel connection", file=log, flush=True)
        else:
            assert "TUNNEL_TOKEN" not in os.environ
            assert args[-2:] == ["--url", "http://127.0.0.1:18080"]
            if mode == "crash":
                sys.exit(1)
            print(
                "Quick Tunnel https://mock-cat-1234.trycloudflare.com",
                file=log,
                flush=True,
            )
            print("Registered tunnel connection", file=log, flush=True)
    time.sleep(60)
elif args == ["status", "--json"]:
    print(
        json.dumps(
            {
                "BackendState": "NeedsLogin" if mode == "logged-out" else "Running",
                "Self": {"DNSName": "mock-node.example.ts.net."},
                "CertDomains": []
                if mode == "no-certs"
                else ["mock-node.example.ts.net"],
            }
        )
    )
elif args == ["serve", "status", "--json"]:
    mapping = root / "mapping.json"
    print(mapping.read_text() if mapping.exists() else "{}")
elif args[0] == "serve":
    record()
    port = args[1].split("=", 1)[1]
    mapping = root / "mapping.json"
    if args[-1] == "off":
        sys.exit(1)
    else:
        existing = json.loads(mapping.read_text()) if mapping.exists() else {}
        (root / "mapping.new").write_text(
            json.dumps(
                {
                    **existing,
                    "Foreground": {
                        "mock-session": {
                            "TCP": {port: {"HTTPS": True}},
                            "Web": {
                                f"mock-node.example.ts.net:{port}": {
                                    "Handlers": {"/": {"Proxy": args[-1]}}
                                }
                            },
                        }
                    },
                }
            )
        )

        def close_session(signum, frame):
            status = json.loads(mapping.read_text())
            status.pop("Foreground", None)
            if status:
                mapping.write_text(json.dumps(status))
            else:
                mapping.unlink()
            sys.exit(0)

        signal.signal(signal.SIGTERM, close_session)
        (root / "mapping.new").replace(mapping)
        time.sleep(60)
else:
    sys.exit(1)

import argparse
import asyncio
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import threading
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path
from secrets import token_urlsafe

import httpx

from fixtures import load_seed
from ledger_agent.planner import MODEL_ENV_NAMES, configure_model, probe_model


SERVICES = ("erp", "access", "crm", "documents")


def read_timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("Provide a timezone-aware timestamp")
    return parsed


async def bootstrap(client, urls, control_key, anchor_date=None, start_at=None):
    headers = {"X-Ledger-Control": control_key}
    erp = urls["erp"]
    response = await client.get(f"{erp}/internal/erp/demo", headers=headers)
    if response.status_code == 404:
        seed = load_seed(anchor_date)
        initial_clock = start_at or read_timestamp(seed["default_request_at"])
    else:
        response.raise_for_status()
        existing = response.json()
        saved_anchor = date.fromisoformat(existing["anchor_date"])
        initial_clock = read_timestamp(existing["initial_clock_at"])
        if (anchor_date is not None and anchor_date != saved_anchor) or (
            start_at is not None and start_at != initial_clock
        ):
            raise ValueError("Use --reset to change the initial date or clock")
        seed = load_seed(saved_anchor)

    directory = {field: seed[field] for field in ("accounts", "entities")}
    by_source = {source: [] for source in ("erp", "crm", "documents")}
    for event in seed["events"]:
        if read_timestamp(event["recorded_at"]) <= initial_clock:
            by_source[event["source"]].append(event)

    state_response = await client.post(f"{erp}/internal/erp/bootstrap", headers=headers, json={
        **directory,
        **{key: seed[key] for key in ("fixture_id", "anchor_date", "timezone", "policy")},
        "initial_clock_at": initial_clock.isoformat(),
        "events": by_source["erp"],
    })
    state_response.raise_for_status()
    response = await client.post(
        f"{urls['crm']}/internal/crm/bootstrap", headers=headers, json=directory,
    )
    response.raise_for_status()
    for source in ("crm", "documents"):
        if by_source[source]:
            response = await client.post(
                f"{urls[source]}/internal/{source}/events", headers=headers, json=by_source[source],
            )
            response.raise_for_status()
    response = await client.post(
        f"{urls['access']}/internal/access/bootstrap", headers=headers, json=seed["sessions"],
    )
    response.raise_for_status()
    state = state_response.json()
    return {
        "urls": urls, "sessions": response.json(), "control_key": control_key,
        **{key: state[key] for key in ("fixture_id", "anchor_date", "initial_clock_at", "clock_at")},
    }


def start_services(state_dir, processes, model, *, factories=None, output=None):
    factories = factories or {}
    control_key = token_urlsafe(32)
    service_keys = {name: token_urlsafe(32) for name in ("access", "crm", "documents")}
    with ExitStack() as stack:
        sockets = {}
        urls = {}
        names = SERVICES + (("agent",) if model or "agent" in factories else ())
        for name in names:
            bound = stack.enter_context(socket.socket())
            bound.bind(("127.0.0.1", 0))
            sockets[name] = bound
            urls[name] = f"http://127.0.0.1:{bound.getsockname()[1]}"
        for name, bound in sockets.items():
            fd = bound.fileno()
            env = {
                **{key: value for key, value in os.environ.items() if key not in MODEL_ENV_NAMES},
                "LEDGER_DATABASE": str(state_dir / f"{name}.sqlite"),
                "LEDGER_ERP_URL": urls["erp"],
                "LEDGER_ACCESS_URL": urls["access"],
                "LEDGER_CRM_URL": urls["crm"],
                "LEDGER_DOCUMENTS_URL": urls["documents"],
            }
            if name == "agent":
                if model:
                    env.update(model.child_env())
                for key in ("LEDGER_CONTROL_KEY", "LEDGER_SERVICE_KEY", "LEDGER_CRM_KEY", "LEDGER_DOCUMENTS_KEY"):
                    env.pop(key, None)
            else:
                env["LEDGER_CONTROL_KEY"] = control_key
                env["LEDGER_SERVICE_KEY"] = service_keys[name if name != "erp" else "access"]
            if name == "erp":
                env["LEDGER_CRM_KEY"] = service_keys["crm"]
                env["LEDGER_DOCUMENTS_KEY"] = service_keys["documents"]
            processes.append(subprocess.Popen(
                [sys.executable, "-m", "ledger_demo.serve",
                 factories.get(name, f"ledger_{name}:create_app"), str(fd)],
                env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                pass_fds=(fd,), start_new_session=True,
            ))
    return urls, control_key


async def prepare(urls, processes, control_key, anchor_date, start_at):
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        pending = set(urls)
        async with asyncio.timeout(15):
            while pending:
                if any(process.poll() is not None for process in processes):
                    raise RuntimeError("A stand-in exited before becoming healthy")
                for name in list(pending):
                    try:
                        response = await client.get(f"{urls[name]}/health")
                    except httpx.RequestError:
                        continue
                    if response.is_success:
                        pending.remove(name)
                if pending:
                    await asyncio.sleep(0.05)
        return await bootstrap(client, urls, control_key, anchor_date, start_at)


def stop_services(processes):
    for process in processes:
        if process.poll() is None:
            process.terminate()
    for process in processes:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def run(args):
    model = None
    if not args.stand_ins_only:
        model = configure_model()
        asyncio.run(probe_model(model))
        print(f"Verified model {model.provider}/{model.model}", flush=True)
    state_dir = args.state_dir.resolve()
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state_dir / "launcher.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("A demo is already running in this state directory") from exc
        info_path = state_dir / "api.json"
        temporary_info = state_dir / "api.json.tmp"
        info_path.unlink(missing_ok=True)
        temporary_info.unlink(missing_ok=True)
        if args.reset:
            for name in (*SERVICES, "agent"):
                for suffix in ("", "-wal", "-shm", "-journal"):
                    (state_dir / f"{name}.sqlite{suffix}").unlink(missing_ok=True)

        processes = []
        stop = threading.Event()
        previous_handlers = {
            sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            urls, control_key = start_services(state_dir, processes, model)
            info = asyncio.run(prepare(urls, processes, control_key, args.anchor_date, args.at))
            if model:
                info["model"] = {"provider": model.provider, "id": model.model}
            temporary_info.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
            temporary_info.replace(info_path)
            for name, url in urls.items():
                print(f"{name:10} {url}/docs", flush=True)
            print(f"Demo clock {info['clock_at']}", flush=True)
            print(f"Demo sessions and API addresses: {info_path}", flush=True)
            while not stop.wait(0.2):
                if any(process.poll() is not None for process in processes):
                    raise RuntimeError("A stand-in exited")
        finally:
            stop_services(processes)
            info_path.unlink(missing_ok=True)
            temporary_info.unlink(missing_ok=True)
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description="Start the local ledger agent and stand-ins")
    parser.add_argument("--state-dir", type=Path, default=Path("var/ledger-demo"))
    parser.add_argument("--reset", action="store_true", help="Clear the local demo databases")
    parser.add_argument("--stand-ins-only", action="store_true", help="Start the four stand-ins without a model")
    parser.add_argument("--anchor-date", type=date.fromisoformat, metavar="YYYY-MM-DD")
    parser.add_argument("--at", type=read_timestamp, metavar="TIMESTAMP")
    args = parser.parse_args()
    old_mask = os.umask(0o077)
    try:
        run(args)
    except (EOFError, KeyboardInterrupt):
        parser.exit(1, "ledger-demo: setup cancelled\n")
    except (OSError, RuntimeError, ValueError, httpx.HTTPError) as exc:
        parser.exit(1, f"ledger-demo: {exc}\n")
    finally:
        os.umask(old_mask)


if __name__ == "__main__":
    main()

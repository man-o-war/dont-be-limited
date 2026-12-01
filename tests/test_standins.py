import json
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path

import httpx

from fixtures import load_seed
from ledger_access import create_app as access_app
from ledger_contracts.runtime import Settings
from ledger_crm import create_app as crm_app
from ledger_demo import bootstrap, read_timestamp
from ledger_documents import create_app as documents_app
from ledger_erp import create_app as erp_app


ANCHOR = date(2030, 1, 2)
START = read_timestamp("2030-01-02T11:00:00+05:30")
CORRECTION = {
    "account_id": "KT", "entity_id": "KT-A", "event_id": "CN1-A2",
    "credit_id": "CN1", "invoice_id": "A2", "previous_allocation_id": "CN1-A1",
}


def auth(token):
    return {"Authorization": f"Bearer {token}"}


class ServiceTransport(httpx.AsyncBaseTransport):
    def __init__(self, apps):
        self.transports = {name: httpx.ASGITransport(app=app) for name, app in apps.items()}
        self.after_authorization = None
        self.after_snapshot = None
        self.after_execution = None

    async def handle_async_request(self, request):
        response = await self.transports[request.url.host].handle_async_request(request)
        if request.url.path == "/access/check" and response.is_success and self.after_authorization:
            await self.after_authorization()
        if request.url.path == "/erp/snapshots" and response.is_success and self.after_snapshot:
            await self.after_snapshot()
        if request.url.path.endswith("/execute") and response.is_success and self.after_execution:
            await self.after_execution()
        return response


class StandInCase(unittest.IsolatedAsyncioTestCase):
    start_at = START

    async def asyncSetUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = directory
        factories = {"erp": erp_app, "access": access_app, "crm": crm_app, "documents": documents_app}
        self.urls = {name: f"http://{name}" for name in factories}
        self.control = {"X-Ledger-Control": "test-control-key"}
        apps = {}
        self.settings = {}
        for name, factory in factories.items():
            self.settings[name] = Settings(
                database=directory / f"{name}.sqlite",
                erp_url=self.urls["erp"], access_url=self.urls["access"],
                control_key=self.control["X-Ledger-Control"],
                service_key=f"{'access' if name == 'erp' else name}-key",
                crm_key="crm-key", documents_key="documents-key",
            )
            apps[name] = factory(self.settings[name])
        self.transport = ServiceTransport(apps)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(transport=self.transport))
        for app in apps.values():
            app.state.http = self.client
        self.manifest = await bootstrap(
            self.client, self.urls, self.control["X-Ledger-Control"], ANCHOR, self.start_at,
        )
        self.tokens = self.manifest["sessions"]

    async def advance(self, value):
        response = await self.client.post(
            "http://erp/internal/erp/clock", headers=self.control, json={"clock_at": value},
        )
        response.raise_for_status()

    async def snapshot(self, actor, **request):
        return await self.client.post(
            "http://erp/erp/snapshots", headers=auth(self.tokens[actor]), json={"account_id": "KT", **request},
        )


class StandInHTTPTests(StandInCase):
    async def test_buyer_and_rep_see_different_entity_scopes(self):
        for actor, expected in (("buyer-a", {"KT-A"}), ("rep-west", {"KT-A", "KT-B"})):
            for reference in ("Kumar Traders", "KT"):
                resolved = await self.client.post(
                    "http://crm/crm/resolve", headers=auth(self.tokens[actor]), json={"reference": reference},
                )
                self.assertEqual(set(resolved.raise_for_status().json()["matches"][0]["entity_ids"]), expected)
            result = (await self.snapshot(actor)).raise_for_status().json()
            self.assertEqual({entity["id"] for entity in result["entities"]}, expected)
            self.assertEqual({item["entity_id"] for item in result["records"] if "entity_id" in item}, expected)
            self.assertEqual(bool(result["fx_quotes"]), actor == "rep-west")
        buyer = (await self.snapshot("buyer-a")).json()
        self.assertNotIn("B1", {version["id"] for version in buyer["source_versions"]})
        self.assertEqual((await self.snapshot("buyer-a", entity_ids=["KT-A", "KT-B"])).status_code, 403)
        for headers in ({}, auth("invalid-token")):
            denied = await self.client.post("http://erp/erp/snapshots", headers=headers, json={"account_id": "KT"})
            self.assertEqual(denied.status_code, 401)

    async def test_evidence_permissions_and_publication(self):
        request = {"account_id": "KT", "evidence_ids": ["D2", "MAIL-1"]}
        response = await self.client.post(
            "http://documents/documents/evidence", headers=auth(self.tokens["buyer-a"]), json=request,
        )
        records = response.raise_for_status().json()["evidence"]
        self.assertEqual([record["id"] for record in records], ["D2", "MAIL-1"])
        self.assertEqual(records[0]["term_days"], 21)
        self.assertIn("approve", records[1]["text"])
        deny = await self.client.post(
            "http://documents/documents/evidence",
            headers=auth(self.tokens["buyer-a"]), json={**request, "entity_ids": ["KT-B"]},
        )
        self.assertEqual(deny.status_code, 403)
        self.assertNotIn("text", deny.json())
        snapshot = (await self.snapshot("rep-west")).json()
        self.assertNotIn("text", next(event for event in snapshot["records"] if event["id"] == "MAIL-1"))

        new = {
            "id": "D4", "source": "documents", "kind": "amendment_pending",
            "entity_id": "KT-A", "term_days": 40, "terms_start_on": "2030-01-06",
            "recorded_at": "2030-01-02T11:02:00+05:30", "effective_at": "2030-01-02T11:10:00+05:30",
        }
        route = "http://documents/internal/documents/events"
        self.assertEqual((await self.client.post(route, json=[new])).status_code, 403)
        self.assertEqual((await self.client.post(route, headers=self.control, json=[new])).status_code, 422)
        evidence = {**request, "evidence_ids": ["D4"]}
        staged = await self.client.post(
            "http://documents/documents/evidence", headers=auth(self.tokens["rep-west"]), json=evidence,
        )
        self.assertEqual(staged.status_code, 403)
        await self.advance(new["recorded_at"])
        self.assertEqual((await self.client.post(route, headers=self.control, json=[new])).status_code, 200)
        self.assertEqual(
            (await self.client.post(route, headers=self.control, json=[{**new, "term_days": 41}])).status_code, 409,
        )
        result = (await self.snapshot("rep-west")).json()
        self.assertNotIn("D4", {item["id"] for item in result["records"]})
        await self.advance(new["effective_at"])
        result = (await self.snapshot("rep-west")).json()
        self.assertIn("D4", {item["id"] for item in result["records"]})

    async def test_delegate_expiry_and_territory_transfer(self):
        before = (await self.snapshot("rep-delegate")).raise_for_status().json()
        self.assertEqual(len(before["entities"]), 2)
        self.assertEqual((await self.snapshot("rep-delegate", account_id="SS")).status_code, 403)
        self.assertEqual((await self.snapshot("rep-north")).status_code, 403)
        await self.advance("2030-01-02T11:30:00+05:30")
        self.assertEqual((await self.snapshot("rep-delegate")).status_code, 403)
        transfer = next(event for event in load_seed(ANCHOR)["events"] if event["id"] == "KT-NORTH")
        await self.advance(transfer["recorded_at"])
        response = await self.client.post(
            "http://crm/internal/crm/events", headers=self.control, json=[transfer],
        )
        response.raise_for_status()
        self.assertEqual((await self.snapshot("rep-west", as_of="2029-12-29")).status_code, 403)
        result = (await self.snapshot("rep-north", as_of="2029-12-29")).raise_for_status().json()
        self.assertEqual(result["authority_revision"], "KT-NORTH")
        self.assertTrue(any(item["id"] == "KT-WEST" for item in result["records"]))

    async def test_inflight_expiry_withholds_snapshot(self):
        async def expire():
            await self.advance("2030-01-02T11:30:00+05:30")

        self.transport.after_authorization = expire
        response = await self.snapshot("rep-delegate")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": "Operation denied"})

    async def test_credit_move_is_atomic_idempotent_and_historical(self):
        before = (await self.snapshot("rep-west")).raise_for_status().json()
        self.assertEqual(before["credit_allocations"][0]["invoice_id"], "A1")
        await self.advance("2030-01-02T12:00:00+05:30")
        route = "http://erp/erp/credit-moves"
        self.assertEqual(
            (await self.client.post(route, headers=auth(self.tokens["rep-west"]), json=CORRECTION)).status_code, 403,
        )
        finance = auth(self.tokens["finance-west"])
        moved = (await self.client.post(route, headers=finance, json=CORRECTION)).raise_for_status().json()
        retry = (await self.client.post(route, headers=finance, json=CORRECTION)).raise_for_status().json()
        self.assertEqual(retry, moved)
        self.assertEqual(
            (await self.client.post(route, headers=finance, json={**CORRECTION, "invoice_id": "A1"})).status_code, 409,
        )
        self.assertEqual(
            (await self.client.post(route, headers=finance, json={**CORRECTION, "event_id": "another"})).status_code, 409,
        )
        after = (await self.snapshot("rep-west")).raise_for_status().json()
        historical = (await self.snapshot("rep-west", as_of="2030-01-02T11:59:59+05:30")).raise_for_status().json()
        self.assertGreater(after["account_revision"], before["account_revision"])
        self.assertEqual(after["account_revision"], moved["event_revision"])
        self.assertEqual(after["credit_allocations"][0]["invoice_id"], "A2")
        self.assertEqual(historical["credit_allocations"][0]["invoice_id"], "A1")
        self.assertEqual(sum(event["id"] == moved["event_id"] for event in after["records"]), 1)

        resumed = await bootstrap(self.client, self.urls, self.control["X-Ledger-Control"])
        self.assertEqual(resumed["anchor_date"], ANCHOR.isoformat())
        self.assertEqual(resumed["sessions"], self.tokens)
        self.assertEqual(resumed["clock_at"], "2030-01-02T12:00:00+05:30")
        self.assertEqual((await self.snapshot("rep-west")).json()["account_revision"], after["account_revision"])


class SeparateProcessTest(unittest.TestCase):
    def test_launcher_scope_restart_and_reset(self):
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
        except PermissionError:
            self.skipTest("This environment denies loopback socket binds")
        state_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = self.enterContext((state_dir / "launcher.log").open("w+"))

        def start(*flags):
            process = subprocess.Popen(
                [sys.executable, "-c", "from ledger_demo import main; main()",
                 "--stand-ins-only", "--state-dir", str(state_dir), *flags], stdout=log, stderr=log,
            )
            self.addCleanup(stop, process)
            deadline = time.monotonic() + 20
            manifest = state_dir / "api.json"
            while time.monotonic() < deadline:
                if manifest.exists():
                    return process, json.loads(manifest.read_text())
                if process.poll() is not None:
                    break
                time.sleep(0.05)
            log.seek(0)
            self.fail(f"Launcher never published its manifest\n{log.read()}")

        def stop(process):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)

        def snapshot(info, session_id, client):
            return client.post(
                f"{info['urls']['erp']}/erp/snapshots",
                headers=auth(info["sessions"][session_id]), json={"account_id": "KT"},
            ).raise_for_status().json()

        with httpx.Client(timeout=5, trust_env=False) as client:
            process, original = start("--anchor-date", ANCHOR.isoformat(), "--at", START.isoformat())
            self.assertEqual(len(set(original["urls"].values())), 4)
            for url in original["urls"].values():
                client.get(f"{url}/health").raise_for_status()
            buyer = snapshot(original, "buyer-a", client)
            rep = snapshot(original, "rep-west", client)
            self.assertEqual({entity["id"] for entity in buyer["entities"]}, {"KT-A"})
            self.assertEqual({entity["id"] for entity in rep["entities"]}, {"KT-A", "KT-B"})
            client.post(
                f"{original['urls']['erp']}/internal/erp/clock",
                headers={"X-Ledger-Control": original["control_key"]},
                json={"clock_at": "2030-01-02T12:00:00+05:30"},
            ).raise_for_status()
            client.post(
                f"{original['urls']['erp']}/erp/credit-moves",
                headers=auth(original["sessions"]["finance-west"]), json=CORRECTION,
            ).raise_for_status()
            stop(process)

            restarted, restored = start()
            self.assertEqual(restored["anchor_date"], original["anchor_date"])
            self.assertEqual(restored["sessions"], original["sessions"])
            self.assertEqual(restored["clock_at"], "2030-01-02T12:00:00+05:30")
            self.assertEqual(snapshot(restored, "rep-west", client)["credit_allocations"][0]["invoice_id"], "A2")
            stop(restarted)

            reset_process, reset = start("--reset", "--anchor-date", ANCHOR.isoformat(), "--at", START.isoformat())
            self.assertNotEqual(reset["sessions"], original["sessions"])
            clean = snapshot(reset, "rep-west", client)
            self.assertEqual(clean["account_revision"], rep["account_revision"])
            self.assertEqual(clean["records"], rep["records"])
            stop(reset_process)

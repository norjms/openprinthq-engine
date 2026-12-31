"""A print on a Prusa has its file's name: PrusaLink's status says only the job's number (OPHQ-350)."""

import httpx

from backend.app.services.octoprint.octoprint_client import PrusaLinkClient


async def test_the_name_of_each_print_is_asked_once():
    now = {"id": 7, "state": "PRINTING", "name": "clip.bgcode", "ok": True}
    asked, started, ended = [], [], []

    def answer(req: httpx.Request):
        if req.url.path == "/api/v1/status":
            job = {"id": now["id"], "progress": 5} if now["id"] else None
            return httpx.Response(200, json={"printer": {"state": now["state"]}, **({"job": job} if job else {})})
        if req.url.path == "/api/v1/job":
            asked.append(now["id"])
            if not now["ok"]:
                return httpx.Response(500)
            return httpx.Response(
                200, json={"id": now["id"], "file": {"name": "CLIP~1.BGC", "display_name": now["name"]}}
            )
        return httpx.Response(200, json={"firmware": "6.4.0"})

    printer = PrusaLinkClient("192.0.2.9", serial_number="prusalink:1", api_key="k")
    printer._on_print_start = lambda d: started.append(d["filename"])
    printer._on_print_complete = lambda d: ended.append((d["filename"], d["status"]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        for _ in range(3):
            await printer._poll_once(http)
        now.update(id=None, state="FINISHED")
        await printer._poll_once(http)
        assert (asked, started, ended) == ([7], ["clip.bgcode"], [("clip.bgcode", "completed")])
        # The next print never carries the name of the one before.
        now.update(id=8, state="PRINTING", name="lid.bgcode", ok=False)
        await printer._poll_once(http)
        assert printer.state.gcode_file is None
        now.update(ok=True)
        await printer._poll_once(http)
        assert printer.state.gcode_file == "lid.bgcode" and asked == [7, 8, 8]

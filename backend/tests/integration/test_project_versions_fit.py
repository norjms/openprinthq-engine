"""Project versions, and re-slicing for another bed without changing a model's angle to it (fit_to_bed)."""

from __future__ import annotations

import io

import httpx
import pytest
from httpx import AsyncClient

from backend.app.api.routes.library import _fit_stages, _left_the_bed
from backend.tests.integration.test_library_slice_api import (
    _install_mock_sidecar,
    _make_3mf_with_settings,
    _wait_for_job,
    slice_test_setup,  # noqa: F401  (fixture)
)

STL = b"solid probe\nendsolid probe\n"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_versions_are_folders_under_the_project(async_client: AsyncClient):
    project = (await async_client.post("/api/v1/projects/", json={"name": "Riser"})).json()

    first = await async_client.post(f"/api/v1/projects/{project['id']}/versions", json={})
    second = await async_client.post(f"/api/v1/projects/{project['id']}/versions", json={"label": "taller"})

    assert first.status_code == 200, first.text
    a, b = first.json(), second.json()
    assert (a["version"], b["version"]) == (1, 2)
    assert a["root_folder_id"] == b["root_folder_id"]
    assert b["name"].startswith("v2 · ") and b["name"].endswith("· taller")
    folders = (await async_client.get(f"/api/v1/library/folders/by-project/{project['id']}")).json()
    assert {f["id"] for f in folders} >= {a["root_folder_id"], a["folder_id"], b["folder_id"]}


@pytest.mark.asyncio
@pytest.mark.integration
async def test_versions_list_their_files_newest_first(async_client: AsyncClient):
    project = (await async_client.post("/api/v1/projects/", json={"name": "Nutcracker"})).json()
    v1 = (await async_client.post(f"/api/v1/projects/{project['id']}/versions", json={})).json()
    v2 = (await async_client.post(f"/api/v1/projects/{project['id']}/versions", json={})).json()
    for folder, name in ((v1["folder_id"], "one.stl"), (v2["folder_id"], "two.stl")):
        up = await async_client.post(
            "/api/v1/library/files",
            params={"folder_id": folder, "generate_stl_thumbnails": False},
            files={"file": (name, io.BytesIO(STL), "model/stl")},
        )
        assert up.status_code == 200, up.text

    listed = await async_client.get(f"/api/v1/projects/{project['id']}/versions")

    assert listed.status_code == 200, listed.text
    versions = listed.json()["versions"]
    assert [v["version"] for v in versions] == [2, 1]
    assert [[f["filename"] for f in v["files"]] for v in versions] == [["two.stl"], ["one.stl"]]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_version_of_a_missing_project_is_refused(async_client: AsyncClient):
    assert (await async_client.post("/api/v1/projects/999999/versions", json={})).status_code == 404


def test_fit_stages_never_orient():
    assert [s[0] for s in _fit_stages(False)] == ["as_laid_out", "moved", "turned_flat"]
    assert [s[0] for s in _fit_stages(True)] == ["moved", "turned_flat"]
    # (name, arrange, flat turns, align to Y): arrange's own Y-axis turn is off whenever arrange runs.
    assert _fit_stages(False)[1] == ("moved", True, False, False)
    assert _fit_stages(False)[2] == ("turned_flat", True, True, False)


def test_left_the_bed_reads_the_slicers_reasons():
    assert _left_the_bed(
        "The plate has nothing to slice: it is empty, or no object on it is both printable and fully inside the print volume."
    )
    assert _left_the_bed("Some objects are located over the boundary of the heated bed.")
    assert not _left_the_bed("The temperature difference of the filaments used is too large.")


def _off_bed() -> httpx.Response:
    return httpx.Response(
        status_code=500,
        json={
            "message": (
                "Slicing failed with error from slicer: No object is fully inside the print volume. "
                "Arrange ran without rotations."
            ),
            "details": "Slicer process failed (exit code 206)",
        },
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_fit_to_bed_moves_then_turns_flat_and_never_orients(async_client: AsyncClient, slice_test_setup):  # noqa: F811
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "POST" or not request.url.path.rstrip("/").endswith("/slice"):
            return httpx.Response(404)
        body = bytes(request.content)
        bodies.append(body)
        if b'name="allowRotations"' not in body:
            return _off_bed()
        return httpx.Response(
            status_code=200,
            content=_make_3mf_with_settings(),
            headers={"x-print-time-seconds": "10", "x-filament-used-g": "0.1", "x-filament-used-mm": "1.0"},
        )

    _install_mock_sidecar(handler)
    response = await async_client.post(
        f"/api/v1/library/files/{slice_test_setup['src_file_id']}/slice",
        json={
            "printer_preset_id": slice_test_setup["printer_id"],
            "process_preset_id": slice_test_setup["process_id"],
            "filament_preset_id": slice_test_setup["filament_id"],
            "fit_to_bed": True,
        },
    )
    assert response.status_code == 202, response.text
    final = await _wait_for_job(async_client, response.json()["job_id"])
    assert final["status"] == "completed", final

    assert len(bodies) == 3
    assert b'name="arrange"' not in bodies[0] and b'name="alignToYAxis"' not in bodies[0]
    assert b'name="arrange"' in bodies[1] and b'name="allowRotations"' not in bodies[1]
    assert b'name="alignToYAxis"\r\n\r\n0' in bodies[1]
    assert b'name="allowRotations"' in bodies[2]
    assert all(b'name="orient"' not in b for b in bodies)
    info = (await async_client.get(f"/api/v1/library/files/{final['result']['library_file_id']}")).json()
    assert (info.get("file_metadata") or info.get("metadata") or {}).get("fit_to_bed") == "turned_flat"


@pytest.mark.asyncio
@pytest.mark.integration
async def test_fit_to_bed_refuses_auto_orient(async_client: AsyncClient, slice_test_setup):  # noqa: F811
    response = await async_client.post(
        f"/api/v1/library/files/{slice_test_setup['src_file_id']}/slice",
        json={
            "printer_preset_id": slice_test_setup["printer_id"],
            "process_preset_id": slice_test_setup["process_id"],
            "filament_preset_id": slice_test_setup["filament_id"],
            "fit_to_bed": True,
            "auto_orient": True,
        },
    )
    assert response.status_code == 422


def _sliced_ok(request: httpx.Request) -> httpx.Response:
    if request.method != "POST" or not request.url.path.rstrip("/").endswith("/slice"):
        return httpx.Response(404)
    return httpx.Response(
        status_code=200,
        content=_make_3mf_with_settings(),
        headers={"x-print-time-seconds": "10", "x-filament-used-g": "0.1", "x-filament-used-mm": "1.0"},
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_reslice_lands_in_the_folder_asked_for(async_client: AsyncClient, slice_test_setup):  # noqa: F811
    project = (await async_client.post("/api/v1/projects/", json={"name": "Hinge"})).json()
    version = (await async_client.post(f"/api/v1/projects/{project['id']}/versions", json={"label": "A1 mini"})).json()
    _install_mock_sidecar(_sliced_ok)

    response = await async_client.post(
        f"/api/v1/library/files/{slice_test_setup['src_file_id']}/slice",
        json={
            "printer_preset_id": slice_test_setup["printer_id"],
            "process_preset_id": slice_test_setup["process_id"],
            "filament_preset_id": slice_test_setup["filament_id"],
            "output_folder_id": version["folder_id"],
        },
    )
    assert response.status_code == 202, response.text
    final = await _wait_for_job(async_client, response.json()["job_id"])
    assert final["status"] == "completed", final

    listed = (await async_client.get(f"/api/v1/projects/{project['id']}/versions")).json()["versions"]
    assert [f["id"] for f in listed[0]["files"]] == [final["result"]["library_file_id"]]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_a_reslice_into_a_missing_folder_is_refused(async_client: AsyncClient, slice_test_setup):  # noqa: F811
    _install_mock_sidecar(_sliced_ok)
    response = await async_client.post(
        f"/api/v1/library/files/{slice_test_setup['src_file_id']}/slice",
        json={
            "printer_preset_id": slice_test_setup["printer_id"],
            "process_preset_id": slice_test_setup["process_id"],
            "filament_preset_id": slice_test_setup["filament_id"],
            "output_folder_id": 987654,
        },
    )
    assert response.status_code == 404, response.text

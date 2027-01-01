from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from monkeybot.core.workspace import create_workspace_storage
from monkeybot.core.workspace.protocol import WorkspaceStorage


@pytest_asyncio.fixture(
    params=[
        pytest.param("local", id="local"),
    ],
)
async def workspace_storage(tmp_path: Path, request) -> WorkspaceStorage:
    if request.param == "local":
        root = tmp_path / "contract_root"
        root.mkdir()
        return create_workspace_storage("local://" + str(root.resolve()))
    raise AssertionError(request.param)


@pytest.mark.asyncio
async def test_protocol_roundtrip(workspace_storage: WorkspaceStorage) -> None:
    await workspace_storage.write_text("p/t.txt", "hello")
    assert await workspace_storage.read_text("p/t.txt") == "hello"


@pytest.mark.asyncio
async def test_protocol_append(workspace_storage: WorkspaceStorage) -> None:
    await workspace_storage.append_text("a.log", "1")
    await workspace_storage.append_text("a.log", "2")
    assert await workspace_storage.read_text("a.log") == "12"


@pytest.mark.asyncio
async def test_protocol_move(workspace_storage: WorkspaceStorage) -> None:
    await workspace_storage.write_text("src.md", "x")
    await workspace_storage.move("src.md", "dst.md")
    assert await workspace_storage.exists("src.md") is False
    assert await workspace_storage.read_text("dst.md") == "x"


@pytest.mark.asyncio
async def test_protocol_aclose(workspace_storage: WorkspaceStorage) -> None:
    assert isinstance(workspace_storage, WorkspaceStorage)
    await workspace_storage.aclose()


def test_cloud_workspace_storage_implements_protocol() -> None:
    from unittest.mock import MagicMock

    from monkeybot.core.workspace.gcs import GCSWorkspaceStorage
    from monkeybot.core.workspace.s3 import S3WorkspaceStorage

    gcs = GCSWorkspaceStorage.__new__(GCSWorkspaceStorage)
    gcs._client = MagicMock()
    s3 = S3WorkspaceStorage.__new__(S3WorkspaceStorage)
    s3._s3 = MagicMock()
    assert isinstance(gcs, WorkspaceStorage)
    assert isinstance(s3, WorkspaceStorage)

# A failed .torrent download must not print the key its URL may hold:
# httpx puts the full URL in the error message.

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

import src.trackers.COMMON as common_module
from src.trackers.COMMON import COMMON


@pytest.mark.parametrize("param", ["passkey", "torrent_pass"])
def test_download_error_hides_the_key(monkeypatch: Any, tmp_path: Path, param: str) -> None:
    (tmp_path / "tmp" / "uuid").mkdir(parents=True)
    printed: list[str] = []
    real_client = httpx.AsyncClient

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(common_module.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(lambda _r: httpx.Response(401)), **kw))
    monkeypatch.setattr(common_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(common_module.console, "print", lambda *args, **_kwargs: printed.append(" ".join(map(str, args))))

    meta = {"base_dir": str(tmp_path), "uuid": "uuid"}
    asyncio.run(COMMON({"TRACKERS": {}}).download_tracker_torrent(meta, "T411", downurl=f"https://site.example/download.php?id=1&{param}=topsecret", cross=True))

    assert any("401" in line for line in printed)
    assert not any("topsecret" in line for line in printed)

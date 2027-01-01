import os
from pathlib import Path

import pytest
from support import posix_only

from roadie.engine import serving
from roadie.engine.errors import RoadieError


# (spec) Command line
@posix_only
def test_restart_request_limit_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serving, "_REQUEST_LIMIT", 2)
    with serving.serving_requests(tmp_path, ("api", "web")) as inbox:
        assert serving.request_restart(tmp_path, "api", None) == os.getpid()
        assert serving.request_restart(tmp_path, "web", None) == os.getpid()
        with pytest.raises(RoadieError, match="too many restart requests"):
            serving.request_restart(tmp_path, "api", None)
        assert inbox.take() == ["api", "web"]
        assert inbox.take() == []
        serving.request_restart(tmp_path, "api", None)
    assert sorted(path.name for path in inbox.directory.iterdir()) == [".registry.lock"]

"""pytest 全局夹具：每个用例在独立临时数据目录里重载整个应用。"""

import importlib
import os

import pytest
from fastapi.testclient import TestClient


def _reload_app(data_dir):
    os.environ["ARTIFACT_DATA_DIR"] = str(data_dir)
    config = importlib.import_module("app.config")
    importlib.reload(config)
    storage = importlib.import_module("app.storage")
    importlib.reload(storage)
    takedowns = importlib.import_module("app.takedowns")
    importlib.reload(takedowns)
    recovery = importlib.import_module("app.recovery")
    importlib.reload(recovery)
    bootstrap = importlib.import_module("app.bootstrap")
    importlib.reload(bootstrap)
    main = importlib.import_module("app.main")
    importlib.reload(main)
    return config, takedowns, recovery, bootstrap, main


@pytest.fixture()
def ctx(tmp_path):
    data_dir = tmp_path / "data"
    config, takedowns, recovery, bootstrap, main = _reload_app(data_dir)
    result = bootstrap.bootstrap()
    assert result["initialized"] is True
    store = takedowns.TakedownStore(config.TAKEDOWN_DB)
    manager = recovery.RecoveryManager()
    app = main.create_app(store, manager)
    with TestClient(app) as client:
        yield {
            "client": client,
            "config": config,
            "takedowns": takedowns,
            "recovery": recovery,
            "main": main,
            "data_dir": data_dir,
        }

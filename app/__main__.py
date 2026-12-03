"""容器入口：先幂等初始化，再起 uvicorn。"""

import uvicorn

from .bootstrap import bootstrap
from .config import TAKEDOWN_DB
from .main import create_app
from .recovery import RecoveryManager
from .takedowns import TakedownStore

bootstrap()

takedown_store = TakedownStore(TAKEDOWN_DB)
manager = RecoveryManager()
app = create_app(takedown_store, manager)


if __name__ == "__main__":
    uvicorn.run("app.__main__:app", host="0.0.0.0", port=8000)

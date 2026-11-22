import nonebot
from nonebot.adapters.onebot.v11 import Adapter as ONEBOT_V11Adapter

from src.db_tuning import ensure_chatrecorder_indexes
from src.gc_tuning import configure_gc_tuning
from src.logging_config import configure_logging
from src.runtime_profiler import configure_runtime_profiler

configure_logging()
nonebot.init()

driver = nonebot.get_driver()
driver.register_adapter(ONEBOT_V11Adapter)

nonebot.load_from_toml("pyproject.toml")
driver.on_startup(ensure_chatrecorder_indexes)
configure_runtime_profiler(driver)
configure_gc_tuning()

if __name__ == "__main__":
    nonebot.run()

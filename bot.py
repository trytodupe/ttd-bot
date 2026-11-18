import nonebot
from nonebot.adapters.onebot.v11 import Adapter as ONEBOT_V11Adapter

from src.db_tuning import ensure_chatrecorder_indexes
from src.logging_config import configure_logging

configure_logging()
nonebot.init()

driver = nonebot.get_driver()
driver.register_adapter(ONEBOT_V11Adapter)

nonebot.load_from_toml("pyproject.toml")
driver.on_startup(ensure_chatrecorder_indexes)

if __name__ == "__main__":
    nonebot.run()
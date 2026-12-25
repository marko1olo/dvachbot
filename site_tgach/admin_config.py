import os

# Список Telegram ID администраторов, которым будут доступны
# функции модерации на сайте.
try:
    from common.config import ADMIN_IDS as CONFIG_ADMIN_IDS
    ADMIN_IDS = CONFIG_ADMIN_IDS
except ImportError:
    admin_env = os.getenv("ADMINS", "")
    ADMIN_IDS = {int(y) for x in admin_env.split(",") if (y := x.strip()).isascii() and y.isdecimal()}

try:
    from site_tgach.security import IP_BAN_LIST
except ImportError:
    IP_BAN_LIST = {}

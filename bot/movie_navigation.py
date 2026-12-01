"""Movie-channel navigation buttons shared by new posts and historical updates."""
from telethon import Button

from post_navigation import DELIVERY_MENU_URL, VENUE_MENU_URL
from welcome import BOT_URL, CONTACT_URL, MOVIES_URL

MOVIE_BUTTON_ROWS = (
    (("外送", DELIVERY_MENU_URL, "success"),
     ("福利专区", "https://t.me/cryymk", "primary"),
     ("会所", VENUE_MENU_URL, "success")),
    (("🎬 影视目录", MOVIES_URL, "primary"),),
    (("昊天机器人助理", BOT_URL, "primary"),
     ("联系昊天", CONTACT_URL, "primary")),
)


def movie_buttons():
    return [[Button.url(text, url, style=style) for text, url, style in row]
            for row in MOVIE_BUTTON_ROWS]

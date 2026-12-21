"""Movie-channel navigation buttons shared by new posts and historical updates."""
from telethon import Button

from link_registry import label as link_label, url as link_url
from post_navigation import check_alert_row
from welcome import MOVIES_URL

MOVIE_LAYOUT = (
    (("delivery.menu", "success"), ("welfare", "primary"), ("venue.menu", "success")),
    (("movies", "primary"),),
    (("bot.main", "primary"), ("contact.haotian", "primary")),
)


def movie_button_rows():
    rows = []
    for row in MOVIE_LAYOUT:
        built = []
        for key, style in row:
            if key == "movies":
                built.append(("🎬 影视目录", MOVIES_URL, style))
            else:
                built.append((link_label(key), link_url(key), style))
        rows.append(tuple(built))
    return tuple(rows)


def movie_buttons(include_check=False):
    rows = [[Button.url(text, url, style=style) for text, url, style in row]
            for row in movie_button_rows()]
    if include_check:
        label, url, _, style = check_alert_row()[0]
        rows.append([Button.url(label, url, style=style)])
    return rows


def __getattr__(name):
    if name == "MOVIE_BUTTON_ROWS":
        return movie_button_rows()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

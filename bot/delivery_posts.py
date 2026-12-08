"""Shared delivery publication grouping, exact deduplication and visibility."""
from delivery_ingest import exact_media_keys
from image_hash import ImageDeduper

MIN_AGE = 18


def _message_link(row):
    channel_id = str(row.get("channel_id") or "")
    if not channel_id or not row.get("message_id"):
        return None
    numeric = channel_id[4:] if channel_id.startswith("-100") else channel_id.lstrip("-")
    return f"https://t.me/c/{numeric}/{row['message_id']}"


def _group_key(row):
    return (row.get("channel_id"), row["media_group_id"]) if row.get("media_group_id") else None


def _min_age(current, new):
    if current is None:
        return new
    if new is None:
        return current
    return min(current, new)


def permitted_rows(rows):
    """Keep historical age flags, including captioned albums and similar flagged photos."""
    rows = [row for row in rows if row["media_type"] in {"photo", "video"}]
    parent = list(range(len(rows)))

    def root(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    seen = {}
    protected_albums = {_group_key(row) for row in rows if (row.get("caption") or "").strip()}
    group_types = {}
    for row in rows:
        group_types.setdefault(_group_key(row), set()).add(row["media_type"])
    protected_albums.update(group for group, kinds in group_types.items()
                            if {"photo", "video"} <= kinds)
    images = ImageDeduper()
    for index, row in enumerate(rows):
        keys = exact_media_keys(row)
        group = _group_key(row)
        if group is not None and group in protected_albums:
            keys.append(("album", group))
        # Near-image matches only propagate existing safety flags; they never merge identities.
        if row.get("image_hash"):
            keys.append(("safety_hash", images.key_for(row["image_hash"], index)))
        for key in keys:
            if key in seen:
                parent[root(index)] = root(seen[key])
            else:
                seen[key] = index
    ages = {}
    for index, row in enumerate(rows):
        key = root(index)
        ages[key] = _min_age(ages.get(key), row.get("age"))
    return [row for index, row in enumerate(rows)
            if ages[root(index)] is None or ages[root(index)] >= MIN_AGE]


def build_delivery_posts(rows, categories=None, *, deduplicate=True):
    """Captioned albums are one person; uncaptioned photos/videos are independent."""
    categories = categories or {}
    rows = list(rows)
    permitted = {row["id"] for row in permitted_rows(rows)}
    captions = {}
    conflicts = set()
    for row in rows:
        group = _group_key(row)
        if group is not None and (row.get("caption") or "").strip():
            captions.setdefault(group, row["caption"].strip())
        if row.get("ingest_status") == "conflict":
            conflicts.add(group)
    posts = []
    grouped = {}
    for row in rows:
        if row["media_type"] not in {"photo", "video"}:
            continue
        group = _group_key(row)
        person_id = row.get("person_id")
        if person_id is not None:
            key = ("person", person_id, categories.get(row["id"]))
        elif group is not None and group in captions and group not in conflicts:
            key = ("album", group)
        else:
            key = ("media", row["id"])
        if not deduplicate:
            key = ("album", group) if group in captions and group not in conflicts else ("media", row["id"])
        post = grouped.get(key)
        if post is None:
            post = {
                "id": f"p{person_id}" if key[0] == "person" else f"g{row['id']}" if key[0] == "album" else f"m{row['id']}",
                "description": captions.get(group, (row.get("caption") or "").strip()),
                "category": categories.get(row["id"]), "age": None,
                "media": [], "link": _message_link(row), "_keys": set(),
            }
            grouped[key] = post
            posts.append(post)
        keys = set(exact_media_keys(row))
        # A blocked publication must not hide another, unrelated album of the same person.
        if row["id"] not in permitted:
            continue
        post["age"] = _min_age(post["age"], row.get("age"))
        if not keys or not post["_keys"].intersection(keys):
            post["media"].append({"id": row["id"], "type": row["media_type"]})
        post["_keys"].update(keys)
    result = []
    seen = set()
    for post in posts:
        keys = post.pop("_keys")
        if not post["media"]:
            continue
        # Only unassigned standalone duplicates need collapsing here; personnel already group by id.
        duplicate = deduplicate and post["id"].startswith("m") and bool(seen.intersection(keys))
        seen.update(keys)
        if not duplicate:
            result.append(post)
    return result


def filter_delivery_posts(posts):
    return [post for post in posts if post.get("age") is None or post["age"] >= MIN_AGE]


def public_person_media(rows, categories=None, category=None):
    posts = build_delivery_posts(rows, categories)
    if category:
        posts = [post for post in posts if post.get("category") in (None, category)]
    return [item for post in posts for item in post["media"]]


def attendance_publication(rows, media, start, end, shift):
    if shift != "晚班":
        return None
    rows = permitted_rows(rows)
    visible_ids = {item["id"] for item in media}
    visible_keys = {key for row in rows if row["id"] in visible_ids for key in exact_media_keys(row)}
    return max((
        row["created_at"] for row in rows
        if (row["id"] in visible_ids or visible_keys.intersection(exact_media_keys(row)))
        and row["media_type"] in {"photo", "video"} and not row.get("archive_only", False)
        and start <= row["created_at"] < end
    ), default=None)

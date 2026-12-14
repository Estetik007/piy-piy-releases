"""Generate launcher news and verify the exact files before uploading a release."""
import hashlib
import json
import re
import shutil
import sys
import zipfile
from datetime import date
from pathlib import Path

from PIL import Image

GAME_KEYS = ("url", "size", "sha256", "game_files")
GAME_FILES = {"piy-piy.exe", "piy-piy.pck"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def version(value):
    require(isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", value), "Invalid version")
    return tuple(map(int, value.split(".")))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def metadata(path):
    return {"size": path.stat().st_size, "sha256": digest(path)}


def copy_text(value, limit):
    require(isinstance(value, str) and 0 < len(value.strip()) <= limit and "\0" not in value, "Missing or invalid article text")
    return value.strip()


def body(story):
    lines = [story.get("lead", "")]
    for field in ("added", "fixed"):
        lines.extend(story.get(field, []))
    lines.extend(section["text"] for section in story.get("sections", []))
    return " ".join(" ".join(lines).casefold().split())


def article(source, channel, previous, base, assets):
    # A separate, versioned editorial input is required. Never inherit the
    # last article just because the launcher binary is unchanged.
    story = json.loads((source / "story.json").read_text(encoding="utf-8"))
    game = channel["game_version"]
    require(story.pop("game_version") == game, "Article belongs to a different game")
    revision = story.pop("revision", 1)
    require(type(revision) is int and 1 <= revision < 2**32, "Invalid revision")
    if previous["game_version"] == game:
        require(revision > previous.get("article_revision", 0), "Increase article revision for a correction")
    require(story.keys() <= {"title","lead","cover","sections","added","fixed"}, "Unknown article fields")
    story["title"] = copy_text(story["title"], 100)
    story["lead"] = copy_text(story["lead"], 460)
    for field in ("added", "fixed"):
        if field in story:
            require(isinstance(story[field], list) and len(story[field]) <= 6, "Invalid highlights")
            story[field] = [copy_text(note, 180) for note in story[field]]
    sections = story["sections"]
    require(isinstance(sections, list) and 1 <= len(sections) <= 12, "Invalid section count")
    photos = [story["cover"]] if "cover" in story else []
    for section in sections:
        require(section.keys() <= {"heading","text","image"}, "Unknown section fields")
        section["heading"] = copy_text(section["heading"], 140)
        section["text"] = copy_text(section["text"], 3600)
        if "image" in section:
            photos.append(section["image"])
    require(body(story) != body(previous.get("article") or {}), "Cannot recycle the previous article")
    require(len(photos) <= 8, "Too many screenshots")
    if game == "0.2.0":
        require(photos, "0.2.0 requires screenshots of the actual game")
    seen = set()
    for photo in photos:
        require(photo.keys() <= {"url","caption"}, "Unknown photo fields")
        name = photo["url"]
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\.(?:png|jpg|jpeg)", name), "Expected a local screenshot")
        path = source / name
        require(0 < path.stat().st_size <= 4 * 1024**2, "Invalid image size")
        with Image.open(path) as image:
            require(image.format in ("PNG","JPEG") and image.width <= 2048 and image.height <= 1440, "Incompatible screenshot")
            image.load()
        checksum = digest(path)
        require(checksum not in seen, "Duplicate screenshot")
        seen.add(checksum)
        assets.add(name)
        photo["url"] = copy_text(base + name, 650)
        photo["caption"] = copy_text(photo["caption"], 220)
    channel.update(article_kind="game", article_version=game, article_revision=revision, article=story)


def checked_archive(channel, previous_issues, previous):
    game = channel["game_version"]
    require(channel["article_kind"] == "game" and channel["article_version"] == game,
            "The cover must feature the current game")
    current = dict(version=game, kind="game", revision=channel["article_revision"],
                   date=channel["date"], article=channel["article"])
    index = {}
    for item in previous_issues:
        key = item.get("kind") or "game", item["version"]
        require(key not in index, "Duplicate archived article")
        index[key] = item
    # A missing previous index must not erase the last game article.
    prior = previous.get("article_version")
    if prior and previous.get("article_kind") == "game":
        index.setdefault(("game", prior), dict(version=prior, kind="game",
                         revision=previous.get("article_revision", 0), date=previous["date"],
                         article=previous["article"]))
    index.pop(("game", game), None)
    new_title = " ".join(current["article"]["title"].casefold().split())
    new_body = body(current["article"])
    for (kind, number), item in index.items():
        if kind == "game":
            require(version(number) < version(game), "A newer game would hide the current cover")
        old = item.get("article")
        if old:
            require(" ".join(old["title"].casefold().split()) != new_title, "Duplicate headline")
            require(body(old) != new_body, "Duplicate article body")
    return [current, *index.values()]


def prepare(source, output, previous, repo, release, previous_issues):
    version(release)
    require(all(p.is_file() and not p.is_symlink() for p in source.iterdir()), "Only regular files are accepted")
    channel = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    require(set(channel) == {*GAME_KEYS, "date", "installer", "version", "game_version"}, "Unexpected or missing manifest fields")
    date.fromisoformat(channel["date"])
    game, launcher = channel["game_version"], channel["version"]
    require(version(game) >= version(previous["game_version"]) and version(launcher) >= version(previous["version"]), "Version rollback")
    require(release in (game, launcher), "Tag does not match the game or launcher")
    channel.update(release_version=release, news=[])
    base = f"https://github.com/{repo}/releases/download/v{release}/"
    assets = set()
    has_story = (source / "story.json").is_file()
    if has_story:
        article(source, channel, previous, base, assets)
    else:
        require(game == previous["game_version"] and previous.get("article_version") == game
                and previous.get("article_kind") == "game", "New game version requires its own story.json")
        for key in ("article", "article_kind", "article_version", "article_revision", "date"):
            channel[key] = previous[key]

    if game == previous["game_version"]:
        require(all(channel[key] == previous[key] for key in GAME_KEYS), "Launcher update changes the game payload")
    else:
        require(game == release and channel["sha256"] != previous["sha256"], "Game version or payload was reused")
        require(set(channel["game_files"]) == GAME_FILES, "Incomplete game")
        def verify_zip(name, record, expected):
            path = source / name
            require(record["url"] == base + name and all(record[k] == v for k,v in metadata(path).items()), "Archive metadata mismatch")
            with zipfile.ZipFile(path) as z:
                require(sorted(z.namelist()) == sorted(expected), "Wrong game files")
                for file in expected:
                    info = channel["game_files"][file]
                    require(0 < z.getinfo(file).file_size == info["size"] <= 1 << 30, "Invalid game size")
                    with z.open(file) as data:
                        require(hashlib.file_digest(data, "sha256").hexdigest() == info["sha256"], "Invalid game file checksum")
            assets.add(name)
        verify_zip(f"piy-piy-{game}-x64.zip", channel, GAME_FILES)
        for file in GAME_FILES:
            verify_zip(f"{file}-{game}-x64.zip", channel["game_files"][file]["archive"], [file])

    if launcher == previous["version"]:
        require(channel["installer"] == previous["installer"], "Installer changed without a launcher version")
    else:
        setup = f"piy-piy-setup-{launcher}-x64.exe"
        require(launcher == release and channel["installer"] == metadata(source / setup), "Wrong launcher installer")
        assets.add(setup)
    full = f"piy-piy-full-{release}-x64.exe"
    if (source / full).exists():
        assets.add(full)
    inputs = {"manifest.json", "story.json"} if has_story else {"manifest.json"}
    require({p.name for p in source.iterdir()} == assets | inputs, "Unexpected payload")
    issues = checked_archive(channel, previous_issues, previous)
    archive = (json.dumps(issues, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    require(len(archive) <= 16 * 1024**2, "News archive exceeds launcher limit")
    raw = (json.dumps(channel, ensure_ascii=False, indent=2) + "\n").encode()
    require(len(raw) <= 65536, "Channel exceeds the launcher's 64 KiB limit")
    output.mkdir()
    for name in assets:
        shutil.copyfile(source / name, output / name)
    (output / "channel.json").write_bytes(raw)
    (output / "news-index.json").write_bytes(archive)
    (output / "SHA256SUMS.txt").write_text("".join(f"{digest(p)}  {p.name}\n" for p in sorted(output.iterdir())))
    print(f"Checked game {game} / launcher {launcher} / article {channel['article_version']} / {channel['article']['title']}")


def check_draft(folder, draft, release):
    require(draft["draft"] and not draft["prerelease"] and draft["tag_name"] == "v" + release, "Wrong draft")
    remote = {a["name"]: a for a in draft["assets"]}
    require(set(remote) == {p.name for p in folder.iterdir()}, "Unexpected release files")
    for path in folder.iterdir():
        asset = remote[path.name]
        require(asset["state"] == "uploaded" and asset["size"] == path.stat().st_size and
                asset["digest"] == "sha256:" + digest(path), "Upload mismatch: " + path.name)


if __name__ == "__main__":
    if sys.argv[1] == "draft":
        check_draft(Path(sys.argv[2]), json.load(sys.stdin), sys.argv[3])
    else:
        src, dest, old, repo, tag, old_index = sys.argv[1:]
        previous_issues = json.loads(Path(old_index).read_text())
        prepare(Path(src), Path(dest), json.loads(Path(old).read_text()), repo, tag, previous_issues)

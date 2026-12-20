from __future__ import annotations

import importlib.util
import logging
import sys
import types
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from discord.ext import commands as dpy_commands


class _ConfigValue:
    def __init__(self, store: dict[str, object], key: str, default: object) -> None:
        self._store = store
        self._key = key
        self._default = default
        self._pending: object = None

    def _read(self) -> object:
        if self._key not in self._store:
            self._store[self._key] = deepcopy(self._default)
        return self._store[self._key]

    def __call__(self) -> _ConfigValue:
        return self

    def __await__(self):
        async def _get() -> object:
            return deepcopy(self._read())

        return _get().__await__()

    async def set(self, value: object) -> None:
        self._store[self._key] = deepcopy(value)

    async def clear(self) -> None:
        self._store.pop(self._key, None)

    async def __aenter__(self) -> object:
        self._pending = deepcopy(self._read())
        return self._pending

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None:
            self._store[self._key] = self._pending
        self._pending = None


class _ConfigScope:
    def __init__(self, store: dict[str, object], defaults: dict[str, object]) -> None:
        self._store = store
        self._defaults = defaults

    def __getattr__(self, name: str) -> _ConfigValue:
        if name not in self._defaults:
            raise AttributeError(name)
        return _ConfigValue(self._store, name, self._defaults[name])


class _StubConfig:
    """Lightweight in-memory replacement for redbot.core.Config."""

    def __init__(self) -> None:
        self._global_defaults: dict[str, object] = {}
        self._guild_defaults: dict[str, object] = {}
        self._global_data: dict[str, object] = {}
        self._guild_data: dict[int, dict[str, object]] = {}
        self._cog_name: Optional[str] = None
        self._identifier: Optional[int] = None

    @classmethod
    def get_conf(
        cls,
        cog_instance: object,
        identifier: int,
        force_registration: bool = False,
        custom_group: object = None,
        cog_name: Optional[str] = None,
    ) -> _StubConfig:
        inst = cls()
        inst._cog_name = cog_name or (
            type(cog_instance).__name__ if cog_instance is not None else None
        )
        inst._identifier = identifier
        return inst

    def register_global(self, **kwargs: object) -> None:
        self._global_defaults.update(kwargs)

    def register_guild(self, **kwargs: object) -> None:
        self._guild_defaults.update(kwargs)

    async def all_guilds(self) -> dict[int, dict[str, object]]:
        return deepcopy(self._guild_data)

    def guild(self, guild: object) -> _ConfigScope:
        return self.guild_from_id(int(getattr(guild, "id")))

    def guild_from_id(self, guild_id: int) -> _ConfigScope:
        store = self._guild_data.setdefault(int(guild_id), {})
        return _ConfigScope(store, self._guild_defaults)

    def __getattr__(self, name: str) -> _ConfigValue:
        if name not in self._global_defaults:
            raise AttributeError(name)
        return _ConfigValue(self._global_data, name, self._global_defaults[name])


class _StubVersionInfo:
    def __init__(self, major: int = 3, minor: int = 5, micro: int = 0) -> None:
        self.major, self.minor, self.micro = major, minor, micro

    @classmethod
    def from_str(cls, version_str: str) -> _StubVersionInfo:
        parts = [int(p) for p in version_str.split(".")[:3]]
        return cls(*(parts + [0] * (3 - len(parts))))


class _StubAsyncIter:
    def __init__(self, iterable: Iterable[object], delay: float = 0, steps: int = 1) -> None:
        self._iter = iter(iterable)

    def __aiter__(self) -> _StubAsyncIter:
        return self

    async def __anext__(self) -> object:
        try:
            return next(self._iter)
        except StopIteration as exc:
            raise StopAsyncIteration from exc


class _StubTimedeltaConverter(dpy_commands.Converter):
    def __init__(self, **kwargs: object) -> None:
        self.options = kwargs

    async def convert(self, ctx: dpy_commands.Context, argument: str) -> timedelta:
        return timedelta(seconds=int(argument))


def _humanize_list(items: Iterable[str], *, locale: Optional[str] = None, style: str = "standard") -> str:
    seq = list(items)
    if len(seq) <= 1:
        return "".join(seq)
    if len(seq) == 2:
        return f"{seq[0]} and {seq[1]}"
    return f"{', '.join(seq[:-1])}, and {seq[-1]}"


def _humanize_timedelta(*, timedelta: Optional[timedelta] = None, seconds: Optional[int] = None, **_: object) -> str:
    if timedelta is not None:
        return str(timedelta)
    return f"{seconds or 0} seconds"


def _pagify(text: str, delims: tuple[str, ...] = ("\n",), *, shorten_by: int = 8, page_length: int = 2000, **_: object) -> Iterator[str]:
    if not text:
        return
    step = max(1, page_length - shorten_by)
    for start in range(0, len(text), step):
        yield text[start : start + step]


def _make_pkg(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    mod.__path__ = []
    return mod


def _install_red_commons_stub() -> None:
    if importlib.util.find_spec("red_commons") is not None:
        return

    def _get_logger(name: Optional[str] = None) -> logging.Logger:
        logger = logging.getLogger(name)
        if not hasattr(logger, "verbose"):
            setattr(logger, "verbose", lambda msg, *a, **kw: logger.log(15, msg, *a, **kw))
        if not hasattr(logger, "trace"):
            setattr(logger, "trace", lambda msg, *a, **kw: logger.log(5, msg, *a, **kw))
        return logger

    logging_mod = types.ModuleType("red_commons.logging")
    logging_mod.getLogger = _get_logger
    sys.modules.setdefault("red_commons", _make_pkg("red_commons"))
    sys.modules.setdefault("red_commons.logging", logging_mod)


def _install_redbot_stubs() -> None:
    if importlib.util.find_spec("redbot") is not None:
        return

    redbot_pkg = _make_pkg("redbot")
    redbot_pkg.VersionInfo = _StubVersionInfo
    redbot_pkg.version_info = _StubVersionInfo(3, 5, 0)

    checks_mod = types.ModuleType("redbot.core.checks")
    for fn in ("admin_or_permissions", "mod_or_permissions", "bot_has_permissions", "is_owner"):
        setattr(checks_mod, fn, lambda *a, **kw: (lambda func: func))

    commands_mod = types.ModuleType("redbot.core.commands")
    for attr in dir(dpy_commands):
        if not attr.startswith("__"):
            setattr(commands_mod, attr, getattr(dpy_commands, attr))
    converter_mod = types.ModuleType("redbot.core.commands.converter")
    for attr in dir(dpy_commands.converter):
        if not attr.startswith("__"):
            setattr(converter_mod, attr, getattr(dpy_commands.converter, attr))
    converter_mod.TimedeltaConverter = _StubTimedeltaConverter
    commands_mod.converter = converter_mod

    core_pkg = _make_pkg("redbot.core")
    core_pkg.Config = _StubConfig
    core_pkg.checks = checks_mod
    core_pkg.commands = commands_mod

    bot_mod = types.ModuleType("redbot.core.bot")
    bot_mod.Red = type("Red", (), {})

    i18n_mod = types.ModuleType("redbot.core.i18n")
    i18n_mod.Translator = lambda name, file: (lambda s: s)
    i18n_mod.cog_i18n = lambda _: (lambda cls: cls)

    utils_pkg = _make_pkg("redbot.core.utils")
    utils_pkg.AsyncIter = _StubAsyncIter

    chat_mod = types.ModuleType("redbot.core.utils.chat_formatting")
    chat_mod.humanize_list = _humanize_list
    chat_mod.humanize_timedelta = _humanize_timedelta
    chat_mod.pagify = _pagify

    views_mod = types.ModuleType("redbot.core.utils.views")

    class SimpleMenu:
        def __init__(self, pages: list[object], **kwargs: object) -> None:
            self.pages = pages

        async def start(self, ctx: object) -> None:
            return None

    views_mod.SimpleMenu = SimpleMenu

    menus_mod = types.ModuleType("redbot.vendored.discord.ext.menus")

    class PageSource:
        def get_max_pages(self) -> Optional[int]:
            return None

    class ListPageSource(PageSource):
        def __init__(self, entries: list[object], *, per_page: int = 1) -> None:
            self.entries = entries

        def get_max_pages(self) -> int:
            return max(1, len(self.entries))

    class MenuPages:
        def __init_subclass__(cls, **kwargs: object) -> None:
            super().__init_subclass__()

        def __init__(self, source: PageSource, **kwargs: object) -> None:
            self._source = source
            self.current_page = 0
            self.buttons: dict[object, object] = {}

    class _Position:
        def __init__(self, number: int = 0) -> None:
            self.number = number

    menus_mod.PageSource = PageSource
    menus_mod.ListPageSource = ListPageSource
    menus_mod.MenuPages = MenuPages
    menus_mod.First = _Position
    menus_mod.Last = _Position
    menus_mod.button = lambda emoji, **kwargs: (lambda func: func)

    vendored_ext_pkg = _make_pkg("redbot.vendored.discord.ext")
    vendored_ext_pkg.menus = menus_mod

    for name, module in {
        "redbot": redbot_pkg,
        "redbot.core": core_pkg,
        "redbot.core.checks": checks_mod,
        "redbot.core.commands": commands_mod,
        "redbot.core.commands.converter": converter_mod,
        "redbot.core.bot": bot_mod,
        "redbot.core.i18n": i18n_mod,
        "redbot.core.utils": utils_pkg,
        "redbot.core.utils.chat_formatting": chat_mod,
        "redbot.core.utils.views": views_mod,
        "redbot.vendored": _make_pkg("redbot.vendored"),
        "redbot.vendored.discord": _make_pkg("redbot.vendored.discord"),
        "redbot.vendored.discord.ext": vendored_ext_pkg,
        "redbot.vendored.discord.ext.menus": menus_mod,
    }.items():
        sys.modules.setdefault(name, module)


def _register_starboard_package() -> None:
    root = Path(__file__).resolve().parent.parent
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    importlib.import_module("starboard_new")


_install_red_commons_stub()
_install_redbot_stubs()
_register_starboard_package()

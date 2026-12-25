import sys
import tempfile
import types
from pathlib import Path


try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    class Logger:
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    class Decorators:
        @staticmethod
        def _decorator(*args, **kwargs):
            return lambda func: func

        command = _decorator
        event_message_type = _decorator
        llm_tool = _decorator
        permission_type = _decorator
        regex = _decorator

    class EventMessageType:
        ALL = object()

    class PermissionType:
        ADMIN = object()
        MEMBER = object()

    class Star:
        def __init__(self, context=None):
            self.context = context

    class Plain:
        def __init__(self, text):
            self.text = text

    class Record:
        @classmethod
        def fromURL(cls, url):
            return cls()

        @classmethod
        def fromFileSystem(cls, path):
            return cls()

    class File:
        def __init__(self, name, file="", url=""):
            self.name = name
            self.file = file
            self.url = url

        async def get_file(self, allow_return_url=False):
            return self.url or self.file

    class StarTools:
        data_dir = Path(tempfile.mkdtemp(prefix="music_pro_tests_"))

        @classmethod
        def get_data_dir(cls, plugin_name=None):
            return cls.data_dir

    def register(*args, **kwargs):
        return lambda cls: cls

    modules = {
        name: types.ModuleType(name)
        for name in (
            "astrbot",
            "astrbot.api",
            "astrbot.api.event",
            "astrbot.api.star",
            "astrbot.api.message_components",
            "astrbot.core",
            "astrbot.core.message",
            "astrbot.core.message.components",
            "astrbot.core.config",
            "astrbot.core.config.astrbot_config",
        )
    }
    for name, module in modules.items():
        if name in {"astrbot", "astrbot.api", "astrbot.core"}:
            module.__path__ = []
        sys.modules[name] = module

    modules["astrbot.api"].logger = Logger()
    modules["astrbot.api.event"].filter = Decorators()
    modules["astrbot.api.event"].filter.EventMessageType = EventMessageType
    modules["astrbot.api.event"].filter.PermissionType = PermissionType
    modules["astrbot.api.event"].AstrMessageEvent = object
    modules["astrbot.api.star"].Context = object
    modules["astrbot.api.star"].Star = Star
    modules["astrbot.api.star"].StarTools = StarTools
    modules["astrbot.api.star"].register = register
    modules["astrbot.api.message_components"].Plain = Plain
    modules["astrbot.api.message_components"].File = File
    modules["astrbot.core.message.components"].Record = Record
    modules["astrbot.core.config.astrbot_config"].AstrBotConfig = dict

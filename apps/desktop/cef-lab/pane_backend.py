"""Additional document guard for the local postcard exercise only."""

from contextvars import ContextVar

from ginno_runtime.browser.embedded import PaneBackend as BrowserBackend
from ginno_runtime.browser.embedded import PaneConnection as PaneConnection
from ginno_runtime.browser.embedded import Selection
from ginno_runtime.cua_access import Blocked


demo_selection: ContextVar[Selection | None] = ContextVar("cef_demo_selection", default=None)


class PaneBackend(BrowserBackend):
    def check_selection(self, selection: Selection) -> None:
        if (expected := demo_selection.get()) is not None and expected != selection:
            raise Blocked("CEF_STALE 当前文档或控制权已变化。")

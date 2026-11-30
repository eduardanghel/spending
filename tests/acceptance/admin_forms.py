"""Reading admin pages the way a browser would, for tests that post through the change form.

Kept free of Django imports, so the unit tests and the acceptance job can both use it.
"""

from html.parser import HTMLParser


class FormFields(HTMLParser):
    """The values a browser would post for a change form untouched, hidden inputs included.

    A ticked box posts "on" and an unticked one posts nothing, as in a browser.
    """

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[str, str] = {}
        self._select: str | None = None
        self._textarea: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        name = a.get("name")
        kind = a.get("type")
        if tag == "input" and name and kind == "checkbox":
            if "checked" in a:
                self.data[name] = a.get("value") or "on"
        elif tag == "input" and name and kind != "submit":
            self.data[name] = a.get("value") or ""
        elif tag == "select" and name:
            self._select = name
        elif tag == "option" and self._select and "selected" in a:
            self.data[self._select] = a.get("value") or ""
        elif tag == "textarea" and name:
            self._textarea = name
            self.data[name] = ""

    def handle_data(self, data: str) -> None:
        if self._textarea:
            # Django starts a textarea with a newline that browsers drop.
            text = self.data[self._textarea] + data
            self.data[self._textarea] = text.removeprefix("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "select":
            self._select = None
        elif tag == "textarea":
            self._textarea = None


def form_values(html: str) -> dict[str, str]:
    """What the page's form would post untouched, without the CSRF token."""
    parser = FormFields()
    parser.feed(html)
    return {k: v for k, v in parser.data.items() if k != "csrfmiddlewaretoken"}


class _Messages(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[str] = []
        self._depth = 0  # inside <ul class="messagelist">, counting nested tags

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._depth:
            self._depth += 1
            if tag == "li":
                self.found.append("")
        elif tag == "ul" and "messagelist" in (dict(attrs).get("class") or ""):
            self._depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self._depth:
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._depth > 1 and self.found:
            self.found[-1] += data


def page_messages(html: str) -> list[str]:
    """The messages the admin shows at the top of a page, as plain text."""
    parser = _Messages()
    parser.feed(html)
    return [m.strip() for m in parser.found]

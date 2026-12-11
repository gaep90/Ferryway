"""Masking of definition content for the masked view and diff (one set of functions for both).

- Env-style content (``.env``, env files, Portainer ``Env``, container ``Env``): every value
  becomes ``«hidden:<8 hex>»``; the tag is an HMAC of the stack id, the variable name and the
  value, so equal values compare equal across versions and nothing is revealed.
- Compose YAML (read line by line, so the masked text keeps the file's lines and the diff
  stays readable): values under ``environment``, values of keys matching :data:`SENSITIVE`
  (and everything nested under them), ``KEY=VALUE`` items with such a key, command and
  entrypoint arguments after a matching flag, and URL user-info (``user:password@`` or a token
  alone as the user name). Flow collections (``[...]``, ``{...}``, also over several lines)
  follow the same rules item by item (:class:`_FlowMasker`). Text that does not look like
  block YAML (tabs in the indentation, lines that are neither ``key: value`` nor list items)
  is masked line by line after the first ``:`` or ``=``.
- Docker description (JSON): ``Env`` values, values of matching keys (labels included), every
  value of any ``Options`` or ``DriverOpts`` object at any depth (volume options of a volume,
  of a container's ``HostConfig.Mounts[].VolumeOptions.DriverConfig``, where ``docker run
  --mount type=volume,volume-opt=...`` echoes a CIFS password, network driver options; K4),
  arguments after a matching flag in any list of strings (``Cmd``, ``Healthcheck.Test``...),
  URL user-info.
- Compose YAML ``driver_opts`` (volumes and networks): every value below it is hidden (a CIFS
  ``o: username=...,password=...`` is not under a sensitive key).

Masking is best effort: a secret under an innocent key stays visible. That is why the masked
view is for administrators only and never reaches observers, logs or notifications.
"""

import hashlib
import hmac
import re
from typing import Any

SENSITIVE = re.compile(r"(?i)pass|secret|token|key|auth|credential|cert")
# Objects whose every value is hidden, whatever the keys: driver options (volume, network).
OPTION_KEYS = frozenset({"Options", "DriverOpts"})
COMPOSE_OPTION_KEYS = frozenset({"driver_opts"})
_FLAG = re.compile(
    r"""(?P<flag>--?[\w.-]*(?:pass|secret|token|key|auth|credential|cert)[\w.-]*)"""
    r"""(?P<sep>=|\s+)(?P<value>"[^"]*"|'[^']*'|[^\s,\]]+)""",
    re.IGNORECASE,
)
# User-info is everything between "scheme://" and "@" in the authority: "user:password" or a
# token alone used as the user name ("https://<token>@host/...").
_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<info>[^/@\s]+)@")
_PLAIN_NAME = re.compile(r"^[A-Za-z_][\w.-]*$")
_ENV_LINE = re.compile(
    r"^(?P<lead>\s*(?:export\s+)?)(?P<name>[A-Za-z_][A-Za-z0-9_.-]*)\s*=(?P<value>.*)$"
)
_KEY_LINE = re.compile(
    r"""^(?P<key>"[^"]*"|'[^']*'|[^\s#'"{\[][^:#]*?)\s*:(?:\s+(?P<value>.*)|$)"""
)


class Masker:
    """Masks values with tags bound to one stack (``key``: the definition HMAC key)."""

    def __init__(self, key: bytes, stack_id: str) -> None:
        self._key = key
        self._stack = stack_id

    def tag(self, name: str, value: str) -> str:
        digest = hmac.new(
            self._key, f"mask\0{self._stack}\0{name}\0{value}".encode(), hashlib.sha256
        ).hexdigest()
        return f"«hidden:{digest[:8]}»"

    # --- strings ------------------------------------------------------------------------

    def _flags(self, text: str) -> str:
        def repl(m: re.Match[str]) -> str:
            return f"{m.group('flag')}{m.group('sep')}{self.tag(m.group('flag'), m.group('value'))}"

        return _FLAG.sub(repl, text)

    def _userinfo(self, text: str) -> str:
        def repl(m: re.Match[str]) -> str:
            user, colon, pw = m.group("info").partition(":")
            if not colon:  # a token as the user name
                return f"{m.group('scheme')}{self.tag('url', user)}@"
            return f"{m.group('scheme')}{user}:{self.tag('url', pw)}@"

        return _USERINFO.sub(repl, text)

    def text(self, value: str) -> str:
        """Free text: flag arguments and URL user-info."""
        return self._flags(self._userinfo(value))

    # --- env style ----------------------------------------------------------------------

    def env(self, content: str) -> str:
        """``NAME=value`` lines; comments and blank lines kept, anything else hidden."""
        out: list[str] = []
        lines = content.split("\n")
        i = 0
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                out.append(line)
                i += 1
                continue
            m = _ENV_LINE.match(line)
            if m is None:
                out.append(self.tag("line", line))
                i += 1
                continue
            value = m.group("value")
            raw = value.strip()
            # A quoted value may continue over several lines.
            if raw[:1] in ("'", '"') and not (len(raw) > 1 and raw.rstrip().endswith(raw[0])):
                quote = raw[0]
                while i + 1 < len(lines) and quote not in lines[i + 1]:
                    i += 1
                    value += "\n" + lines[i]
                if i + 1 < len(lines):
                    i += 1
                    value += "\n" + lines[i]
            out.append(f"{m.group('lead')}{m.group('name')}={self.tag(m.group('name'), value)}")
            i += 1
        return "\n".join(out)

    def env_list(self, items: list[str]) -> list[str]:
        out = []
        for item in items:
            name, sep, value = item.partition("=")
            out.append(f"{name}={self.tag(name, value)}" if sep else self.tag("env", item))
        return out

    # --- Compose YAML -----------------------------------------------------------------

    def compose(self, content: str) -> str:
        masked = _ComposeMasker(self).run(content)
        return masked if masked is not None else self.fallback(content)

    def fallback(self, content: str) -> str:
        """Every line hidden after its first ``:`` or ``=``."""
        out = []
        for line in content.split("\n"):
            m = re.search(r"[:=]", line)
            if line.strip().startswith("#") or not line.strip():
                out.append(line)
            elif m is None:
                out.append(self.tag("line", line))
            else:
                out.append(line[: m.end()] + " " + self.tag("line", line[m.end() :]))
        return "\n".join(out)

    # --- Docker description -----------------------------------------------------------

    def docker(self, description: Any) -> Any:
        """A masked copy of the Docker description (``containers``, ``volumes``, ...)."""
        return self._walk(description, path=())

    def _args(self, items: list[Any]) -> list[Any]:
        out: list[Any] = []
        hide_next = False
        for item in items:
            if not isinstance(item, str):
                out.append(item)
                continue
            if hide_next:
                out.append(self.tag("arg", item))
                hide_next = False
                continue
            if item.startswith("-") and SENSITIVE.search(item) and "=" not in item:
                hide_next = True
                out.append(item)
                continue
            out.append(self.text(item))
        return out

    def _walk(self, value: Any, path: tuple[str, ...]) -> Any:
        parent = path[-1] if path else ""
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                key = str(k)
                if key == "Env" and isinstance(v, list):
                    out[k] = self.env_list([str(x) for x in v])
                elif key in OPTION_KEYS and isinstance(v, dict):
                    out[k] = {
                        ok: (ov if ov is None else self.tag(str(ok), str(ov)))
                        for ok, ov in v.items()
                    }
                elif key in ("Cmd", "Entrypoint", "Args", "Test") and isinstance(v, list):
                    out[k] = self._args(v)
                elif (
                    SENSITIVE.search(key)
                    and isinstance(v, (str, int, float))
                    and not isinstance(v, bool)
                ) or (SENSITIVE.search(key) and isinstance(v, (dict, list)) and parent == "Labels"):
                    out[k] = self.tag(key, str(v))
                else:
                    out[k] = self._walk(v, (*path, key))
            return out
        if isinstance(value, list):
            if value and all(isinstance(v, str) for v in value):
                # Any argument list (Cmd, Entrypoint, Args, Healthcheck.Test, ...).
                return self._args(value)
            return [self._walk(v, path) for v in value]
        if isinstance(value, str):
            return self.text(value)
        return value


class _ComposeMasker:
    """Line-oriented masking of block-style Compose YAML (see :meth:`Masker.compose`)."""

    def __init__(self, masker: Masker) -> None:
        self.m = masker
        # (indent, kind, key): kind is "map" (a key whose value is nested below), "hide"
        # (everything below is hidden) or "block" (a literal/folded block scalar).
        self.stack: list[tuple[int, str, str]] = []
        # An open flow collection ([...] or {...}) under a hidden key spanning lines:
        # (key, depth); every continuation line is hidden.
        self.flow: tuple[str, int] | None = None
        # An open flow collection under a key that is not hidden, spanning lines: (head, text,
        # depth). Its lines are collected and masked item by item once it closes.
        self.pending: tuple[str, str, int] | None = None
        # The previous list item was a sensitive flag ("--token"): hide the next item.
        self.hide_next = False

    def _context(self, indent: int) -> None:
        while self.stack and self.stack[-1][0] >= indent:
            self.stack.pop()

    def _hidden(self) -> bool:
        return any(kind == "hide" for _, kind, _ in self.stack)

    def _parent_key(self) -> str:
        for _, kind, key in reversed(self.stack):
            if kind in ("map", "hide"):
                return key
        return ""

    def _hide_value(self, name: str, value: str) -> str:
        comment = ""
        if " #" in value and value.lstrip()[:1] not in ("'", '"'):
            value, _, rest = value.partition(" #")
            comment = " #" + rest
        if not value.strip():
            return value + comment
        return self.m.tag(name, value.strip()) + comment

    def _flow_line(self, indent: int, body: str) -> str:
        assert self.flow is not None
        key, depth = self.flow
        depth += _depth(body)
        self.flow = (key, depth) if depth > 0 else None
        return " " * indent + self.m.tag(key, body)

    def _flush(self, out: list[str]) -> None:
        assert self.pending is not None
        head, text, _ = self.pending
        self.pending = None
        out.extend((head + _FlowMasker(self.m).run(text)).split("\n"))

    def run(self, content: str) -> str | None:
        out: list[str] = []
        for line in content.split("\n"):
            if self.pending is not None:
                head, text, depth = self.pending
                depth += _depth(line)
                self.pending = (head, text + "\n" + line, depth)
                if depth <= 0:
                    self._flush(out)
                continue
            body = line.lstrip(" ")
            indent = len(line) - len(body)
            if not body or body.startswith("#"):
                out.append(line)
                continue
            if body.startswith("\t"):
                return None
            if self.flow is not None:
                out.append(self._flow_line(indent, body))
                continue
            if self.stack and self.stack[-1][1] in ("block", "hide") and indent > self.stack[-1][0]:
                _, kind, key = self.stack[-1]
                text = self.m.tag(key, body) if kind == "hide" else self.m.text(body)
                out.append(" " * indent + text)
                continue
            if body in ("---", "...") or body.startswith("%"):
                out.append(line)
                continue
            self._context(indent)
            prefix = " " * indent
            is_item = False
            while body.startswith("-") and (len(body) == 1 or body[1] == " "):
                is_item = True
                rest = body[1:]
                prefix += "-" + " " * (len(rest) - len(rest.lstrip(" ")))
                body = rest.lstrip(" ")
            if not body:
                out.append(line)
                continue
            parent = self._parent_key()
            hidden = self._hidden() or parent == "environment"
            m = _KEY_LINE.match(body)
            if m is not None:
                self.hide_next = False
                key = m.group("key").strip("'\"")
                value = m.group("value") or ""
                head = body[: len(body) - len(value)]
                key_indent = len(prefix) if is_item else indent
                sensitive = hidden or bool(SENSITIVE.search(key)) or key in COMPOSE_OPTION_KEYS
                first = value.strip()[:1]
                if first in ("", "#"):
                    self.stack.append((key_indent, "hide" if sensitive else "map", key))
                    out.append(prefix + body)
                elif first in ("|", ">"):
                    self.stack.append((key_indent, "hide" if sensitive else "block", key))
                    out.append(prefix + body)
                elif first in ("[", "{"):
                    depth = _depth(value)
                    if sensitive or key == "environment":
                        if depth > 0:
                            self.flow = (key, depth)
                        out.append(prefix + head + self._hide_value(key, value))
                    elif depth > 0:
                        self.pending = (prefix + head, value, depth)
                    else:
                        out.append(prefix + head + _FlowMasker(self.m).run(value))
                elif sensitive:
                    out.append(prefix + head + self._hide_value(key, value))
                else:
                    out.append(prefix + head + self.m.text(value))
                continue
            if not is_item:
                return None
            # A list item holding a plain value: "KEY=VALUE", a command argument...
            name, sep, rest = body.partition("=")
            plain_name = bool(sep) and re.match(r"^['\"]?[A-Za-z_][\w.-]*$", name) is not None
            unquoted = body.strip("'\" ")
            if self.hide_next:
                self.hide_next = False
                out.append(prefix + self.m.tag("arg", body))
                continue
            if not sep and unquoted.startswith("-") and SENSITIVE.search(unquoted):
                self.hide_next = True
                out.append(prefix + body)
                continue
            if hidden:
                if plain_name:
                    out.append(prefix + name + "=" + self._hide_value(name.strip("'\""), rest))
                else:
                    out.append(prefix + self.m.tag(parent or "item", body))
            elif plain_name and SENSITIVE.search(name):
                out.append(prefix + name + "=" + self._hide_value(name.strip("'\""), rest))
            else:
                out.append(prefix + self.m.text(body))
        if self.pending is not None:  # a flow collection that never closes: not YAML
            return None
        return "\n".join(out)


class _Level:
    """One open flow collection in :class:`_FlowMasker`."""

    def __init__(self, hide: bool) -> None:
        self.hide = hide  # every scalar below is hidden (a value of a sensitive key)
        self.key: str | None = None  # the mapping key whose value comes next
        self.hide_next = False  # the previous item was a sensitive flag ("--token")


class _FlowMasker:
    """Masks a flow collection (``[...]`` or ``{...}``, possibly over several lines) scalar by
    scalar, with the rules of the block form: the item after a sensitive flag (exec-form
    ``command: ["app", "--password", "x"]``), ``KEY=VALUE`` items and ``key: value`` pairs with
    a sensitive key (flow-style ``labels``), and free text (flags with ``=``, URL user-info).
    Punctuation, whitespace, line breaks and comments are kept, so the lines stay put."""

    def __init__(self, masker: Masker) -> None:
        self.m = masker

    def run(self, text: str) -> str:
        out: list[str] = []
        levels: list[_Level] = [_Level(hide=False)]
        n = len(text)
        i = 0
        while i < n:
            ch = text[i]
            level = levels[-1]
            if ch in "[{":
                key = level.key
                hide = level.hide or (
                    key is not None
                    and (
                        bool(SENSITIVE.search(key))
                        or key in COMPOSE_OPTION_KEYS
                        or key == "environment"
                    )
                )
                levels.append(_Level(hide=hide))
                out.append(ch)
                i += 1
            elif ch in "]}":
                if len(levels) > 1:
                    levels.pop()
                levels[-1].key = None
                out.append(ch)
                i += 1
            elif ch == ",":
                level.key = None
                out.append(ch)
                i += 1
            elif ch in " \t\n\r:":
                out.append(ch)
                i += 1
            elif ch == "#" and (i == 0 or text[i - 1] in " \t\n"):
                end = text.find("\n", i)
                end = n if end < 0 else end
                out.append(text[i:end])
                i = end
            else:
                i = self._scalar(text, i, level, out)
        return "".join(out)

    def _scalar(self, text: str, i: int, level: _Level, out: list[str]) -> int:
        n = len(text)
        quote = text[i] if text[i] in ("'", '"') else ""
        if quote:
            k = i + 1
            while k < n:
                if quote == '"' and text[k] == "\\":
                    k += 2
                    continue
                if text[k] == quote:
                    if quote == "'" and k + 1 < n and text[k + 1] == "'":
                        k += 2
                        continue
                    break
                k += 1
            inner = text[i + 1 : k]
            end = min(k + 1, n)
        else:
            k = i
            while k < n:
                c = text[k]
                if c in ",[]{}\n":
                    break
                if c == ":" and (k + 1 == n or text[k + 1] in " \t\n,[]{}"):
                    break
                if c == "#" and text[k - 1] in " \t":
                    break
                k += 1
            inner = text[i:k].rstrip(" \t\r")
            end = i + len(inner)
        # A mapping key: a ":" follows (after blanks).
        j = end
        while j < n and text[j] in " \t":
            j += 1
        if j < n and text[j] == ":" and (quote or j + 1 == n or text[j + 1] in " \t\n,[]{}"):
            level.key = inner
            out.append(text[i:end])
            return end
        out.append(self._value(level, inner, quote))
        return end

    def _value(self, level: _Level, inner: str, quote: str) -> str:
        def wrap(t: str) -> str:
            return f"{quote}{t}{quote}"

        key = level.key
        level.key = None
        if level.hide:
            return self.m.tag(key or "item", inner)
        if key is not None:
            if SENSITIVE.search(key) or key in COMPOSE_OPTION_KEYS or key == "environment":
                return self.m.tag(key, inner)
            return wrap(self.m.text(inner))
        if level.hide_next:
            level.hide_next = False
            return self.m.tag("arg", inner)
        if inner.startswith("-") and "=" not in inner and SENSITIVE.search(inner):
            level.hide_next = True
            return wrap(inner)
        name, sep, rest = inner.partition("=")
        if sep and _PLAIN_NAME.match(name) and SENSITIVE.search(name):
            return wrap(f"{name}={self.m.tag(name, rest)}")
        return wrap(self.m.text(inner))


def _depth(text: str) -> int:
    """Open minus closed brackets outside quotes (approximate)."""
    depth = 0
    quote = ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
    return depth

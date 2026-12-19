from __future__ import annotations

import os
from collections.abc import Collection, Mapping, MutableMapping
from dataclasses import dataclass, field

# `dopbase run`'s lists, from core/app/src/constants/config.rs. DOPBASE_ is
# wider than run's six DOPBASE_* names: an app has no reason to get any of them
# from a secret.
_RESERVED = frozenset({"PATH", "HOME", "PS1", "PS2"})
_RESERVED_PREFIXES = ("DOPBASE_", "XDG_", "LC_")
CODE_LOADING = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "NODE_OPTIONS",
        "NODE_PATH",
        "PERL5OPT",
        "PERL5LIB",
        "PYTHONWARNINGS",
        "PYTHONPATH",
        "RUBYOPT",
        "RUBYLIB",
        "JAVA_TOOL_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "_JAVA_OPTIONS",
        "PHPRC",
        "BASH_ENV",
        "PROMPT_COMMAND",
        "ZDOTDIR",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_PROXY_COMMAND",
        "GIT_EXTERNAL_DIFF",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_PAGER",
        "GIT_EDITOR",
        "PAGER",
        "EDITOR",
        "VISUAL",
    }
)
# GIT_CONFIG_COUNT with GIT_CONFIG_KEY_n and GIT_CONFIG_VALUE_n sets any Git
# option, core.sshCommand included.
CODE_LOADING_PREFIXES = ("GIT_CONFIG_",)


@dataclass(frozen=True, slots=True)
class InjectOptions:
    override: bool = False
    """Replace variables that are already set."""
    only: Collection[str] | None = None
    """Only these keys."""
    exclude: Collection[str] = ()
    """Never these keys."""
    prefix: str | None = None
    """Only keys that start with this."""
    allow: Collection[str] = ()
    """Code-loading names (``LD_PRELOAD``, ``PYTHONPATH``, ...) to inject anyway."""
    keep_token: bool = False
    """Leave ``DOPBASE_TOKEN`` in ``os.environ`` after loading."""
    sync: bool = False
    """Write later changes into ``os.environ`` too."""


@dataclass(slots=True)
class InjectResult:
    set: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    """Code-loading names skipped because ``allow`` didn't list them."""


def _canonical(key: str) -> str:
    # Windows env names are case-insensitive, so `path` is PATH there.
    return key.upper() if os.name == "nt" else key


def is_code_loading(key: str) -> bool:
    name = _canonical(key)
    return name in CODE_LOADING or name.startswith(CODE_LOADING_PREFIXES)


def _is_reserved(key: str) -> bool:
    name = _canonical(key)
    return name in _RESERVED or name.startswith(_RESERVED_PREFIXES)


def inject(
    env: MutableMapping[str, str],
    values: Mapping[str, str],
    options: InjectOptions,
    owned: set[str],
) -> InjectResult:
    """Copies ``values`` into ``env``.

    Keys this SDK set earlier (``owned``) may be replaced or removed on a
    later sync; anything else is left alone unless ``override`` is on.
    """
    result = InjectResult()
    only = set(options.only) if options.only is not None else None
    exclude = set(options.exclude)
    allow = set(options.allow)

    for key, value in values.items():
        if (only is not None and key not in only) or key in exclude:
            continue
        if options.prefix and not key.startswith(options.prefix):
            continue
        if _is_reserved(key):
            continue
        if is_code_loading(key) and key not in allow:
            result.blocked.append(key)
            continue
        if key in env and not options.override and key not in owned:
            continue
        env[key] = value
        owned.add(key)
        result.set.append(key)
    for key in list(owned):
        if key not in values:
            env.pop(key, None)
            owned.discard(key)
    return result

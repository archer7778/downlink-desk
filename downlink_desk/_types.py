"""Type aliases shared across the package."""
from collections.abc import Callable
from typing import Any, TypeAlias

#: A decoded JSON object, an API payload or a row turned into a dict.
JSON: TypeAlias = dict[str, Any]
#: Where progress messages go (print, a list's append, the fetch log).
Log: TypeAlias = Callable[[str], None]
